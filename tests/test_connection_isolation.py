from csrf_helpers import csrf_post
import sqlite3
import sys
import threading
from types import SimpleNamespace

import pytest
from flask import g, request

from mailtracker import db
from mailtracker import __main__ as cli
from mailtracker.config import Staff, load_config
from mailtracker.web import create_app


@pytest.fixture
def isolated_app(tmp_path):
    cfg = load_config(tmp_path / "absent.yaml")
    cfg["database"] = str(tmp_path / "isolation.db")
    cfg["logging"]["directory"] = str(tmp_path / "logs")
    cfg["auth"] = {"microsoft": False, "password_login": True}
    observer = db.connect(cfg["database"])
    db.sync_staff(observer, [Staff(name="Admin", email="admin@example.test", role="admin")])
    with observer:
        tid = observer.execute(
            "INSERT INTO tasks(staff_email,title,created_at,due_date) VALUES (?,?,?,?)",
            ("admin@example.test", "Original", db.now(), "2099-01-01")).lastrowid
    app = create_app(cfg, observer)
    app.testing = True
    yield app, observer, cfg, tid
    observer.close()


def client_for(app):
    client = app.test_client()
    with client.session_transaction() as session:
        session["user"] = "admin@example.test"
    return client


def assert_closed(connection):
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")


def test_request_connections_are_distinct_configured_and_closed(isolated_app):
    app, observer, _, _ = isolated_app
    connections = []

    @app.after_request
    def capture(response):
        connection = g.db_conn
        connections.append(connection)
        assert connection is not observer
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        return response

    client = app.test_client()
    assert client.get("/login").status_code == 200
    assert client.get("/login").status_code == 200
    assert connections[0] is not connections[1]
    for connection in connections:
        assert_closed(connection)


def test_worker_rollback_cannot_commit_or_undo_web_mutation(isolated_app, monkeypatch):
    app, observer, cfg, tid = isolated_app
    started, release, web_started = (threading.Event() for _ in range(3))
    stop = threading.Event()
    pipeline = SimpleNamespace(conn=None)
    connections, responses, errors = [], [], []

    @app.before_request
    def signal_web():
        if request.method == "POST":
            web_started.set()

    @app.after_request
    def capture(response):
        connections.append(g.db_conn)
        return response

    def poll_once(config, worker_pipeline):
        connection = worker_pipeline.conn
        connections.append(connection)
        assert connection is not observer
        try:
            with connection:
                connection.execute("UPDATE tasks SET title='Uncommitted worker' WHERE id=?", (tid,))
                db.log_event(connection, tid, "worker", "must roll back")
                started.set()
                assert release.wait(5)
                raise RuntimeError("forced worker rollback")
        finally:
            stop.set()

    monkeypatch.setattr(cli, "poll_once", poll_once)
    worker = threading.Thread(target=cli.poll_forever, args=(cfg, pipeline, stop))
    client = client_for(app)

    def update_web():
        try:
            responses.append(csrf_post(client, f"/task/{tid}", data={"status": "done"}).status_code)
        except BaseException as exc:
            errors.append(exc)

    web = threading.Thread(target=update_web)
    worker.start()
    try:
        assert started.wait(5)
        # A second request can read committed data while the worker has a write transaction.
        assert b"Original" in client_for(app).get(f"/task/{tid}").data
        assert observer.execute("SELECT title FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "Original"
        web.start()
        assert web_started.wait(5)
    finally:
        release.set()
        stop.set()
        worker.join(10)
        if web.ident is not None:
            web.join(10)
    assert not worker.is_alive() and not web.is_alive()
    assert not errors and responses == [302]
    assert pipeline.conn is None
    assert len({id(connection) for connection in connections}) == 3
    for connection in connections:
        assert_closed(connection)
    assert tuple(observer.execute("SELECT title,status FROM tasks WHERE id=?", (tid,)).fetchone()) == (
        "Original", "done")
    assert [row[0] for row in observer.execute("SELECT action FROM task_events")] == ["updated"]


def test_web_rollback_preserves_committed_worker_task_and_event(isolated_app, monkeypatch):
    app, observer, cfg, tid = isolated_app
    pipeline = SimpleNamespace(conn=None)
    stop = threading.Event()
    worker_connections, web_connections = [], []
    log_event = db.log_event

    def poll_once(config, worker_pipeline):
        connection = worker_pipeline.conn
        worker_connections.append(connection)
        with connection:
            connection.execute("UPDATE tasks SET title='Committed worker' WHERE id=?", (tid,))
            log_event(connection, tid, "worker", "committed")
        stop.set()
        return 0

    monkeypatch.setattr(cli, "poll_once", poll_once)
    worker = threading.Thread(target=cli.poll_forever, args=(cfg, pipeline, stop))
    worker.start()
    worker.join(10)
    assert not worker.is_alive() and len(worker_connections) == 1
    assert_closed(worker_connections[0])

    def failing_event(connection, *args, **kwargs):
        web_connections.append(g.db_conn)
        log_event(connection, *args, **kwargs)
        raise RuntimeError("forced web rollback after audit insert")

    monkeypatch.setattr(db, "log_event", failing_event)
    with pytest.raises(RuntimeError, match="forced web rollback"):
        csrf_post(client_for(app), f"/task/{tid}", data={"title": "Failed web", "status": "done"})
    assert len(web_connections) == 1
    assert_closed(web_connections[0])
    assert web_connections[0] is not worker_connections[0]
    assert tuple(observer.execute("SELECT title,status FROM tasks WHERE id=?", (tid,)).fetchone()) == (
        "Committed worker", "open")
    assert [row[0] for row in observer.execute("SELECT action FROM task_events")] == ["worker"]


def test_teardown_rolls_back_unfinished_request_transaction(isolated_app):
    app, observer, _, tid = isolated_app
    connections = []

    @app.after_request
    def unfinished_write(response):
        connection = g.db_conn
        connections.append(connection)
        connection.execute("UPDATE tasks SET title='Unfinished' WHERE id=?", (tid,))
        db.log_event(connection, tid, "unfinished", "must not commit")
        return response

    assert app.test_client().get("/login").status_code == 200
    assert_closed(connections[0])
    assert observer.execute("SELECT title FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "Original"
    assert observer.execute("SELECT COUNT(*) FROM task_events").fetchone()[0] == 0


def test_server_failure_stops_worker_and_closes_connections(isolated_app, monkeypatch):
    _, _, cfg, _ = isolated_app
    setup_connection = db.connect(cfg["database"], initialize=False)
    started, release = threading.Event(), threading.Event()
    connections = []
    monkeypatch.setattr(cli, "_setup", lambda args: (cfg, setup_connection, SimpleNamespace()))
    monkeypatch.setattr(cli, "build_classifier", lambda *args: object())
    monkeypatch.setattr(cli, "staff_path", lambda value: value)

    def poll_once(config, pipeline):
        connections.append(pipeline.conn)
        started.set()
        assert release.wait(5)
        return 0

    def serve(*args, **kwargs):
        try:
            assert started.wait(5)
            raise RuntimeError("forced server failure")
        finally:
            release.set()

    monkeypatch.setattr(cli, "poll_once", poll_once)
    monkeypatch.setitem(sys.modules, "waitress", SimpleNamespace(serve=serve))
    with pytest.raises(RuntimeError, match="forced server failure"):
        cli.cmd_serve(SimpleNamespace(no_poll=False, staff=None, development=True))
    assert_closed(setup_connection)
    assert connections
    for connection in connections:
        assert_closed(connection)
