"""Offline checks for private logs, bounded files and worker readiness."""
import json
import logging
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace

import httpx
import pytest

from mailtracker import db
from mailtracker import __main__ as cli
from mailtracker.classifier import Directory
from mailtracker.config import ConfigurationError, load_config
from mailtracker.observability import SafeJSONFormatter, WorkerHealth, configured_logging, event, worker_health
from mailtracker.sources import GraphMailboxesSource
from mailtracker.web import create_app


PRIVATE = "Bearer synthetic-private-token employee@example.test confidential-email-body"
HEALTH_TOKEN = "b5c7a48d9e120f63a8046c29e15d37b892f6104a97e23c58d6a1f093e742bc65"
AUTHORIZATION = {"Authorization": f"Bearer {HEALTH_TOKEN}"}


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    config = load_config(tmp_path / "absent.yaml")
    config["database"] = str(tmp_path / "test.db")
    config["logging"]["directory"] = str(tmp_path / "logs")
    config["graph"]["sync_out_of_office"] = False
    config["poll_seconds"] = 0
    config["health"]["token_env"] = "M2_TEST_HEALTH_TOKEN"
    monkeypatch.setenv("M2_TEST_HEALTH_TOKEN", HEALTH_TOKEN)
    return config


def records(cfg):
    return [json.loads(line) for line in (Path(cfg["logging"]["directory"]) / "application.jsonl").read_text().splitlines()]


def test_structured_logging_discards_private_messages_exceptions_and_extras(cfg, capsys):
    with configured_logging(cfg, verbose=True):
        logging.getLogger("httpx").debug(PRIVATE)
        logging.getLogger("mailtracker.presence").warning("mailbox %s", PRIVATE)
        try:
            raise RuntimeError(PRIVATE)
        except RuntimeError:
            event("message_failed", logging.ERROR, error=True, created=2, count=PRIVATE, body=PRIVATE)
        event(PRIVATE, token=PRIVATE)
    output = records(cfg)
    combined = json.dumps(output) + capsys.readouterr().err
    assert all(part not in combined for part in PRIVATE.split())
    assert output[2]["event"] == "message_failed"
    assert output[2]["error_type"] == "RuntimeError"
    assert output[2]["created"] == 2 and "count" not in output[2]
    assert output[-1]["event"] == "application_log"
    assert all(record["timestamp"].endswith("+00:00") and record["severity"] for record in output)


def test_rotation_retains_only_bounded_generations(cfg):
    cfg["logging"].update(max_bytes=450, backup_count=2)
    with configured_logging(cfg):
        for _ in range(30):
            event("poll_completed", created=1)
    files = list(Path(cfg["logging"]["directory"]).iterdir())
    assert len(files) == 3
    assert {p.name for p in files} == {"application.jsonl", "application.jsonl.1", "application.jsonl.2"}
    assert all(path.stat().st_size <= 450 for path in files)
    assert all(json.loads(line)["event"] == "poll_completed" for path in files for line in path.read_text().splitlines())


@pytest.mark.parametrize("field,value", [("max_bytes", 0), ("backup_count", 0), ("backup_count", 101)])
def test_unbounded_log_settings_are_rejected(cfg, field, value):
    cfg["logging"][field] = value
    with pytest.raises(ConfigurationError, match="logging"):
        with configured_logging(cfg):
            pytest.fail("invalid retention accepted")


def test_log_open_failure_is_safe_and_fails_startup(cfg, monkeypatch):
    def denied(*args, **kwargs):
        raise PermissionError(PRIVATE)

    monkeypatch.setattr("mailtracker.observability.SafeRotatingHandler", denied)
    with pytest.raises(ConfigurationError, match="permissions and disk space") as caught:
        with configured_logging(cfg):
            pytest.fail("unwritable log accepted")
    assert PRIVATE not in str(caught.value)


def test_runtime_log_write_failure_is_private_and_visible_in_health(cfg, monkeypatch, capsys):
    health = WorkerHealth()
    with configured_logging(cfg) as handler:
        health.log_handler = handler

        def fail(*args):
            raise OSError(PRIVATE)

        monkeypatch.setattr(handler, "shouldRollover", fail)
        logging.getLogger("mailtracker").error(PRIVATE)
        payload, status = health.snapshot()
    assert status == 503 and payload["logging"] == "failed"
    error_output = capsys.readouterr().err
    assert "logging_failed" in error_output and PRIVATE not in error_output


def test_health_reports_failures_stalls_recovery_and_termination():
    clock = [10.0]
    health = WorkerHealth(enabled=True, stale_seconds=30, clock=lambda: clock[0])
    assert health.snapshot()[0]["worker"]["status"] == "starting"
    assert health.snapshot()[1] == 503
    health.begin()
    health.record_failure()
    assert not health.complete()
    assert health.snapshot()[1] == 503
    health.begin()
    assert health.complete()
    assert health.snapshot()[0]["worker"]["status"] == "running"
    assert health.snapshot()[1] == 200
    clock[0] += 31
    assert health.snapshot()[0]["worker"]["status"] == "stale"
    assert health.snapshot()[1] == 503
    health.begin()
    health.complete()
    assert health.snapshot()[1] == 200
    health.finish(expected=False)
    assert health.snapshot()[0]["worker"]["status"] == "terminated"
    assert health.snapshot()[1] == 503


def test_health_detects_an_attached_dead_thread():
    health = WorkerHealth(enabled=True)
    thread = threading.Thread(target=lambda: None)
    health.attach(thread)
    thread.start()
    thread.join(5)
    assert health.snapshot()[0]["worker"]["status"] == "terminated"


def test_health_endpoint_is_safe_uncached_and_reports_worker_readiness(cfg):
    connection = db.connect(cfg["database"])
    health = WorkerHealth(enabled=True)
    app = create_app(cfg, connection, health=health)
    connection.close()
    client = app.test_client()
    response = client.get("/health", headers=AUTHORIZATION)
    assert response.status_code == 503
    assert response.json["worker"]["status"] == "starting"
    assert response.json["web"] == "ok"
    assert response.headers["Cache-Control"] == "no-store"
    health.finish(expected=False)
    response = client.get("/health", headers=AUTHORIZATION)
    assert response.status_code == 503
    assert response.json["worker"]["status"] == "terminated"
    assert "database" not in response.json and PRIVATE not in response.get_data(as_text=True)


def test_disabled_polling_is_explicitly_not_ready(cfg):
    connection = db.connect(cfg["database"])
    app = create_app(cfg, connection)
    connection.close()
    response = app.test_client().get("/health", headers=AUTHORIZATION)
    assert response.status_code == 503 and response.json["worker"]["status"] == "disabled"
    assert response.json["status"] == "disabled"


@pytest.fixture
def monitored_app(cfg):
    connection = db.connect(cfg["database"])
    health = WorkerHealth(enabled=True)
    health.begin()
    health.complete()
    cfg["dashboard"]["behind_proxy"] = True
    app = create_app(cfg, connection, health=health)
    app.testing = True
    connection.close()
    return app, health


@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic ignored"},
    {"Authorization": "Bearer"}, {"Authorization": "Bearer "},
    {"Authorization": "Bearer " + "x" * 257},
    {"Authorization": "Bearer caf\u00e9"},
    {"X-Forwarded-Authorization": f"Bearer {HEALTH_TOKEN}"},
    {"X-Original-Authorization": f"Bearer {HEALTH_TOKEN}"},
    {"X-Health-Token": HEALTH_TOKEN},
    {"X-Forwarded-For": "127.0.0.1", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "localhost"},
    {"Authorization": "Bearer wrong", "X-Forwarded-Authorization": f"Bearer {HEALTH_TOKEN}"},
])
def test_unauthorized_health_requests_reveal_nothing_or_inspect_worker(monitored_app, monkeypatch, headers):
    app, health = monitored_app
    monkeypatch.setattr(health, "snapshot", lambda: pytest.fail("unauthorized health inspection"))
    client = app.test_client()
    with client.session_transaction() as session:
        session["user"] = "admin@example.test"
    response = client.get("/health", headers=headers, environ_overrides={"REMOTE_ADDR": "127.0.0.1"})
    assert response.status_code == 401
    assert response.json == {"error": "Unauthorized"}
    assert response.headers["WWW-Authenticate"] == 'Bearer realm="health"'
    assert response.headers["Cache-Control"] == "no-store"
    assert HEALTH_TOKEN not in response.get_data(as_text=True)


def test_valid_monitor_credential_is_required_even_when_forwarded_headers_are_forged(monitored_app):
    app, _ = monitored_app
    headers = {**AUTHORIZATION, "X-Forwarded-For": "203.0.113.7", "X-Forwarded-Proto": "https",
               "X-Forwarded-Host": "forged.example.test", "X-Forwarded-Authorization": "Bearer wrong"}
    response = app.test_client().get("/health", headers=headers)
    assert response.status_code == 200 and response.json["worker"]["status"] == "running"
    assert HEALTH_TOKEN not in response.get_data(as_text=True)


def test_missing_monitoring_credential_fails_closed(cfg, monkeypatch):
    monkeypatch.delenv("M2_TEST_HEALTH_TOKEN")
    connection = db.connect(cfg["database"])
    app = create_app(cfg, connection)
    connection.close()
    response = app.test_client().get("/health", headers=AUTHORIZATION)
    assert response.status_code == 401 and response.json == {"error": "Unauthorized"}


@pytest.mark.parametrize("value", ["short", "x" * 64, " " + HEALTH_TOKEN, "x" * 257])
def test_invalid_monitor_credential_fails_safely(cfg, monkeypatch, value):
    monkeypatch.setenv("M2_TEST_HEALTH_TOKEN", value)
    with pytest.raises(ConfigurationError, match="Monitoring credential") as caught:
        create_app(cfg, None)
    assert value not in str(caught.value)


def test_monitor_credentials_are_never_accepted_in_urls_or_logged(monitored_app, cfg, capsys):
    app, _ = monitored_app
    client = app.test_client()
    with configured_logging(cfg, verbose=True):
        for headers in ({}, AUTHORIZATION):
            response = client.get("/health", query_string={"token": HEALTH_TOKEN}, headers=headers)
            assert response.status_code == 401 and response.json == {"error": "Unauthorized"}
            assert HEALTH_TOKEN not in response.get_data(as_text=True)
        assert client.get("/health", headers=AUTHORIZATION).status_code == 200
    assert HEALTH_TOKEN not in json.dumps(records(cfg)) + capsys.readouterr().err


@pytest.mark.parametrize("state", ["starting", "running", "stopped", "terminated", "stale", "degraded", "disabled", "logging_failed"])
def test_readiness_status_codes_are_unambiguous(cfg, state):
    clock = [0.0]
    health = WorkerHealth(enabled=state != "disabled", stale_seconds=30, clock=lambda: clock[0])
    if state in ("running", "logging_failed"):
        health.begin()
        health.complete()
    elif state in ("stopped", "terminated"):
        health.finish(expected=state == "stopped")
    elif state == "stale":
        clock[0] = 31
    elif state == "degraded":
        health.begin()
        health.complete(False)
    if state == "logging_failed":
        health.log_handler = SimpleNamespace(failed=True)
    connection = db.connect(cfg["database"])
    app = create_app(cfg, connection, health=health)
    connection.close()
    response = app.test_client().get("/health", headers=AUTHORIZATION)
    assert response.status_code == (200 if state == "running" else 503)
    assert response.json["status"] == ("ok" if state == "running" else state)


@pytest.mark.parametrize("failure", ["recoverable", "connection", "fatal"])
def test_worker_failure_handling_and_cleanup(cfg, monkeypatch, failure):
    initial = db.connect(cfg["database"])
    initial.close()
    health = WorkerHealth(enabled=True)
    stop = threading.Event()
    pipeline = SimpleNamespace(conn=None)
    calls, connections = [], []

    def poll(config, worker):
        calls.append(True)
        connections.append(worker.conn)
        if failure == "fatal":
            raise SystemExit(PRIVATE)
        if len(calls) == 1:
            raise RuntimeError(PRIVATE)
        stop.set()
        return 0

    monkeypatch.setattr(cli, "poll_once", poll)
    if failure == "connection":
        monkeypatch.setattr(cli.db, "connect", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError(PRIVATE)))
    with configured_logging(cfg):
        cli.poll_forever(cfg, pipeline, stop, health)
    assert pipeline.conn is None
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
    output = records(cfg)
    assert PRIVATE not in json.dumps(output)
    names = [record["event"] for record in output]
    assert "worker_started" in names and "worker_stopped" in names
    if failure == "recoverable":
        assert len(calls) == 2 and "poll_failed" in names and "poll_completed" in names
        assert health.cycles == 2 and health.failures == 1 and health.last_success
    else:
        assert "worker_terminated" in names and health.snapshot()[1] == 503


def test_message_failure_is_not_acknowledged_or_reported_as_success(cfg, monkeypatch):
    acknowledged = []
    health = WorkerHealth(enabled=True)

    class Source:
        def fetch(self):
            yield b"private body", lambda: acknowledged.append(True)

    def fail(raw):
        raise ValueError(PRIVATE)

    monkeypatch.setattr(cli, "build_source", lambda *a: Source())
    pipeline = SimpleNamespace(conn=None, worker_health=health, ingest_raw=fail)
    health.begin()
    with configured_logging(cfg):
        assert cli.poll_once(cfg, pipeline) == 0
    assert not health.complete()
    assert health.snapshot()[1] == 503 and not acknowledged
    assert records(cfg)[0]["event"] == "message_failed"


@pytest.mark.parametrize("status", [403, 503])
def test_graph_read_failure_is_visible_without_advancing_cursor(cfg, monkeypatch, status):
    connection = db.connect(cfg["database"])
    monkeypatch.setenv("M2_GRAPH_SECRET", PRIVATE)
    graph = {"tenant_id": "11111111-2222-3333-4444-555555555555", "client_id": "offline", "client_secret_env": "M2_GRAPH_SECRET", "folders": ["inbox"]}

    def handler(request):
        if "oauth2/v2.0/token" in str(request.url):
            return httpx.Response(200, json={"access_token": PRIVATE})
        return httpx.Response(status, text=PRIVATE)

    source = GraphMailboxesSource(graph, connection, ["employee@example.test"], httpx.MockTransport(handler))
    source._save_cursor("employee@example.test", "inbox", "2000-01-01T00:00:00Z")
    health = WorkerHealth(enabled=True)
    pipeline = SimpleNamespace(conn=connection, worker_health=health)
    monkeypatch.setattr(cli, "build_source", lambda *a: source)
    health.begin()
    with configured_logging(cfg):
        assert cli.poll_once(cfg, pipeline) == 0
    assert not health.complete() and health.snapshot()[1] == 503
    assert "source_read_failed" in [record["event"] for record in records(cfg)]
    assert PRIVATE not in json.dumps(records(cfg))
    assert connection.execute("SELECT last_seen FROM mail_cursors").fetchone()[0] == "2000-01-01T00:00:00Z"
    connection.close()


def test_server_lifecycle_logs_and_stops_worker(cfg, monkeypatch):
    connection = db.connect(cfg["database"])
    started = threading.Event()
    stopped = threading.Event()
    monkeypatch.setattr(cli, "_setup", lambda args: (cfg, connection, Directory([])))
    monkeypatch.setattr(cli, "build_classifier", lambda *a: object())

    def poll(config, pipeline, stop, health):
        health.begin()
        health.complete()
        started.set()
        stop.wait(5)
        health.finish(expected=stop.is_set())
        stopped.set()

    def serve(app, **kwargs):
        assert started.wait(5)
        assert app.test_client().get("/health", headers=AUTHORIZATION).status_code == 200
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr(cli, "poll_forever", poll)
    monkeypatch.setitem(sys.modules, "waitress", SimpleNamespace(serve=serve))
    with pytest.raises(RuntimeError):
        cli.cmd_serve(SimpleNamespace(no_poll=False, development=True, staff=None))
    assert stopped.is_set()
    names = [record["event"] for record in records(cfg)]
    assert names == ["application_starting", "application_started", "health_recovered", "application_failed",
                     "application_stopping", "application_stopped"]
    assert PRIVATE not in json.dumps(records(cfg))


def test_health_threshold_defaults_and_validation(cfg):
    cfg["poll_seconds"] = 200
    assert worker_health(cfg, enabled=True).stale_seconds == 600
    cfg["health"]["stale_seconds"] = 100
    with pytest.raises(ConfigurationError, match="greater than poll_seconds"):
        worker_health(cfg, enabled=True)


def test_production_cli_failure_never_prints_private_exception_text(cfg, monkeypatch, capsys):
    def fail(args):
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr(cli, "cmd_serve", fail)
    with configured_logging(cfg):
        with pytest.raises(SystemExit, match="inspect application.jsonl") as caught:
            cli.main(["serve", "--no-poll"])
    assert PRIVATE not in str(caught.value)
    assert PRIVATE not in capsys.readouterr().err
    assert records(cfg)[-1]["event"] == "application_failed"
