"""Offline integration checks for automatic stored-email recovery."""
from __future__ import annotations

import sqlite3
from threading import Event

import httpx
import pytest

from mailtracker import db
from mailtracker import __main__ as cli
from mailtracker.classifier import Directory, RuleClassifier
from mailtracker.config import load_config, load_staff
from mailtracker.observability import WorkerHealth
from mailtracker.pipeline import Pipeline
from mailtracker.sources import GraphMailboxesSource, ImapSource
from test_tracker import ROOT, make


@pytest.fixture
def app_env(tmp_path):
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["environment"] = "development"
    cfg["database"] = str(tmp_path / "automatic-recovery.db")
    cfg["mail_source"] = "imap"
    cfg["routing"]["mode"] = "direct"
    staff = load_staff(ROOT / "staff.example.yaml")
    conn = db.connect(cfg["database"])
    db.sync_staff(conn, staff)
    directory = Directory(staff)
    pipeline = Pipeline(conn, cfg, directory, RuleClassifier(directory))
    try:
        yield cfg, staff, directory, pipeline
    finally:
        if pipeline.conn is not None:
            pipeline.conn.close()


def _mail(index: str):
    return make(
        "client@example.test",
        "sipho@avemel.com",
        "Invoice follow-up",
        "Please send the invoice to the client.",
        headers={"Message-ID": f"<automatic-{index}@example.test>"},
    )


def _make_due_retry(conn, email_id: int):
    with conn:
        conn.execute(
            "UPDATE emails SET recovery_state='RETRY_WAIT',attempt_count=1,"
            "last_attempt_at='2000-01-01T00:00:00+00:00',"
            "next_retry_at='2000-01-01T00:01:00+00:00',"
            "error='AI_TIMEOUT: retry scheduled',error_code='AI_TIMEOUT' WHERE id=?",
            (email_id,),
        )


def test_due_retry_recovers_after_restart_even_if_source_fails(app_env, monkeypatch):
    cfg, staff, directory, first = app_env
    email_id = first.store_raw(_mail("restart"))
    _make_due_retry(first.conn, email_id)
    first.conn.close()

    reopened = db.connect(cfg["database"], initialize=False)
    restarted = Pipeline(reopened, cfg, directory, RuleClassifier(directory))

    class TemporarilyUnavailableSource:
        def fetch(self):
            raise httpx.ConnectError("synthetic source unavailable")
            yield  # Make this a generator without performing network access.

    monkeypatch.setattr(cli, "build_source", lambda *args: TemporarilyUnavailableSource())
    health = WorkerHealth(enabled=True)
    restarted.worker_health = health
    health.begin()

    assert cli.poll_once(cfg, restarted) == 1

    assert health.complete() is False
    row = reopened.execute("SELECT recovery_state,processed_at FROM emails WHERE id=?", (email_id,)).fetchone()
    assert row["recovery_state"] == "COMPLETED"
    assert row["processed_at"] is not None
    assert reopened.execute("SELECT COUNT(*) FROM tasks WHERE email_id=?", (email_id,)).fetchone()[0] == 1
    assert reopened.execute("SELECT COUNT(*) FROM task_events e JOIN tasks t ON t.id=e.task_id "
                            "WHERE t.email_id=?", (email_id,)).fetchone()[0] == 1
    assert reopened.execute("SELECT COUNT(*) FROM email_processing_reservations").fetchone()[0] == 0
    reopened.close()
    restarted.conn = None


def test_bounded_sweep_fairly_processes_pending_and_due_retry_only(app_env):
    _, _, _, pipeline = app_env
    conn = pipeline.conn
    ids = {label: pipeline.store_raw(_mail(label)) for label in
           ("pending", "retry", "pending-later", "retry-later", "blocked", "review")}
    _make_due_retry(conn, ids["retry"])
    _make_due_retry(conn, ids["retry-later"])
    with conn:
        conn.execute(
            "UPDATE emails SET recovery_state='BLOCKED',error='AI unavailable',"
            "error_code='AI_CIRCUIT_BLOCKED',next_retry_at=NULL WHERE id=?",
            (ids["blocked"],),
        )
        conn.execute(
            "UPDATE emails SET recovery_state='REVIEW_REQUIRED',error='Manual review required',"
            "error_code='AI_REFUSAL',next_retry_at=NULL WHERE id=?",
            (ids["review"],),
        )

    assert pipeline.process_due_stored_emails(limit=2) == 2
    states = {row["id"]: row["recovery_state"] for row in conn.execute(
        "SELECT id,recovery_state FROM emails")}
    assert states[ids["pending"]] == "COMPLETED"
    assert states[ids["retry"]] == "COMPLETED"
    assert states[ids["pending-later"]] == "PENDING"
    assert states[ids["retry-later"]] == "RETRY_WAIT"
    assert states[ids["blocked"]] == "BLOCKED"
    assert states[ids["review"]] == "REVIEW_REQUIRED"
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2


def test_graph_retry_after_is_reported_without_advancing_cursor(app_env, monkeypatch):
    cfg, _, _, pipeline = app_env
    cfg["mail_source"] = "graph_mailboxes"
    cfg["graph"].update({
        "tenant_id": "11111111-2222-3333-4444-555555555555",
        "client_id": "synthetic-client",
        "client_secret_env": "AUTOMATIC_GRAPH_SECRET",
        "folders": ["inbox"],
        "domains": ["avemel.com"],
        "sync_out_of_office": False,
    })
    monkeypatch.setenv("AUTOMATIC_GRAPH_SECRET", "synthetic-only")

    def handler(request):
        if request.url.path.endswith("/oauth2/v2.0/token"):
            return httpx.Response(200, json={"access_token": "synthetic-token"})
        return httpx.Response(429, headers={"Retry-After": "19"}, text="synthetic private response")

    source = GraphMailboxesSource(
        cfg["graph"], pipeline.conn, ["sipho@avemel.com"], httpx.MockTransport(handler)
    )
    monkeypatch.setattr(cli, "build_source", lambda *args: source)
    pipeline.source_retry_after_seconds = None

    assert cli.poll_once(cfg, pipeline) == 0
    assert pipeline.source_retry_after_seconds == 19
    cursor = pipeline.conn.execute(
        "SELECT state_kind,cursor_url FROM graph_delta_cursors WHERE tenant_id=?",
        ("11111111-2222-3333-4444-555555555555",),
    ).fetchone()
    assert cursor is not None and cursor["state_kind"] == "INITIAL"
    assert pipeline.conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 0


def test_worker_waits_for_retry_after_and_shuts_down_cleanly(app_env, monkeypatch):
    cfg, _, _, _ = app_env
    stop = _OneWaitStop()
    pipeline = type("WorkerPipeline", (), {"conn": None})()
    health = WorkerHealth(enabled=True)
    opened = []
    real_connect = db.connect

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    def poll(_cfg, worker):
        assert worker.conn is not None
        worker.source_retry_after_seconds = 19
        return 0

    monkeypatch.setattr(cli.db, "connect", connect)
    monkeypatch.setattr(cli, "poll_once", poll)
    cfg["poll_seconds"] = 5

    cli.poll_forever(cfg, pipeline, stop, health)

    assert stop.delays == [19]
    assert pipeline.conn is None and pipeline.stop_event is None
    assert health.snapshot()[0]["worker"]["status"] == "stopped"
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")


def test_imap_source_uses_bounded_io_and_observes_shutdown(monkeypatch):
    monkeypatch.setenv("AUTOMATIC_IMAP_PASSWORD", "synthetic-only")
    calls = []
    kwargs = {}

    class FakeImap:
        def login(self, username, password):
            calls.append("login")

        def select(self, folder):
            calls.append("select")

        def uid(self, command, *args):
            if command == "search":
                return "OK", [b"1"]
            calls.append("fetch")
            return "OK", []

        def logout(self):
            calls.append("logout")

    def connect(*args, **options):
        kwargs.update(options)
        return FakeImap()

    monkeypatch.setattr("mailtracker.sources.imaplib.IMAP4_SSL", connect)
    source = ImapSource({
        "host": "mail.example.test", "username": "synthetic@example.test",
        "password_env": "AUTOMATIC_IMAP_PASSWORD",
    })
    source.stop_event = Event()
    source.stop_event.set()

    assert list(source.fetch()) == []
    assert kwargs["timeout"] == 60
    assert "fetch" not in calls
    assert calls[-1] == "logout"


class _OneWaitStop:
    def __init__(self):
        self.stopped = False
        self.delays = []

    def is_set(self):
        return self.stopped

    def wait(self, timeout=None):
        self.delays.append(timeout)
        self.stopped = True
        return True


def test_admin_mail_log_displays_blocked_and_review_required(app_env):
    cfg, staff, _, pipeline = app_env
    blocked_id = pipeline.store_raw(_mail("visible-blocked"))
    review_id = pipeline.store_raw(_mail("visible-review"))
    with pipeline.conn:
        pipeline.conn.execute(
            "UPDATE emails SET recovery_state='BLOCKED',error='AI unavailable',"
            "error_code='AI_CIRCUIT_BLOCKED' WHERE id=?", (blocked_id,)
        )
        pipeline.conn.execute(
            "UPDATE emails SET recovery_state='REVIEW_REQUIRED',error='Manual review required',"
            "error_code='AI_REFUSAL' WHERE id=?", (review_id,)
        )
    admin = next(person for person in staff if person.role == "admin")
    from mailtracker.web import create_app

    cfg["auth"] = {"microsoft": False, "password_login": True}
    app = create_app(cfg, pipeline.conn)
    app.testing = True
    client = app.test_client()
    with client.session_transaction() as session:
        session["user"] = admin.email

    response = client.get("/emails")
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert "Blocked" in page
    assert "Review Required" in page
