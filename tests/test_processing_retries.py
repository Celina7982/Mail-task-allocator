"""Offline regressions for durable ingestion and Graph cursor replay."""
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from mailtracker import db
from mailtracker import __main__ as cli
from mailtracker.classifier import Directory, RuleClassifier
from mailtracker.config import load_config, load_staff
from datetime import datetime, timezone
from mailtracker import pipeline as pipeline_module
from mailtracker import recovery_policy
from mailtracker import processing_reservations
from mailtracker.pipeline import Pipeline, ProcessingDeferredError
from mailtracker.sources import GraphMailboxesSource

from test_tracker import make

ROOT = Path(__file__).resolve().parent.parent


class RetryClock:
    def __init__(self):
        self.current = datetime(
            2026, 11, 27, 12, 0, tzinfo=timezone.utc
        )

    def now(self):
        return self.current

    def advance_to(self, timestamp):
        value = datetime.fromisoformat(timestamp)

        assert value.tzinfo is not None
        assert value >= self.current

        self.current = value.astimezone(timezone.utc)


@pytest.fixture(autouse=True)
def retry_clock(monkeypatch):
    clock = RetryClock()

    monkeypatch.setattr(
        pipeline_module, "utc_now", clock.now
    )

    monkeypatch.setattr(
        recovery_policy, "utc_now", clock.now
    )

    monkeypatch.setattr(
        processing_reservations, "utc_now", clock.now
    )

    return clock


def advance_retry(clock, conn, email_id):
    row = conn.execute(
        "SELECT recovery_state, next_retry_at "
        "FROM emails WHERE id=?",
        (email_id,),
    ).fetchone()

    assert row["recovery_state"] == "RETRY_WAIT"
    assert row["next_retry_at"] is not None

    clock.advance_to(row["next_retry_at"])


def reservation_row(conn, email_id):
    row = conn.execute(
        "SELECT * FROM email_processing_reservations "
        "WHERE email_id=?",
        (email_id,),
    ).fetchone()

    return tuple(row) if row is not None else None


def assert_deferred(pipeline, conn, raw, email_id, reason):
    before = tuple(conn.execute(
        "SELECT * FROM emails WHERE id=?",
        (email_id,),
    ).fetchone())

    reservation_before = reservation_row(conn, email_id)

    tasks_before = conn.execute(
        "SELECT COUNT(*) FROM tasks"
    ).fetchone()[0]

    events_before = conn.execute(
        "SELECT COUNT(*) FROM task_events"
    ).fetchone()[0]

    with pytest.raises(ProcessingDeferredError) as exc:
        pipeline.ingest_raw(raw)

    assert exc.value.reason == reason

    assert tuple(conn.execute(
        "SELECT * FROM emails WHERE id=?",
        (email_id,),
    ).fetchone()) == before

    assert reservation_row(
        conn, email_id
    ) == reservation_before

    assert conn.execute(
        "SELECT COUNT(*) FROM tasks"
    ).fetchone()[0] == tasks_before

    assert conn.execute(
        "SELECT COUNT(*) FROM task_events"
    ).fetchone()[0] == events_before

    return exc.value


@pytest.fixture
def processing(tmp_path):
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["database"] = str(tmp_path / "retry.db")
    cfg["mail_source"] = "graph_mailboxes"
    cfg["graph"]["sync_out_of_office"] = False
    staff = load_staff(ROOT / "staff.example.yaml")
    directory = Directory(staff)
    conn = db.connect(cfg["database"])
    db.sync_staff(conn, staff)
    pipeline = Pipeline(conn, cfg, directory, RuleClassifier(directory))
    raw = make("client@c.com", "sipho@avemel.com", "Invoice", "Please send the invoice.",
               headers={"Message-ID": "<retry@c>"})
    yield cfg, conn, pipeline, raw
    conn.close()


@pytest.mark.parametrize("failure", ["classifier", "task", "audit", "crash", "legacy"])
def test_failed_or_pending_message_resumes_once(processing, monkeypatch, failure, retry_clock):
    _, conn, pipeline, raw = processing
    original_classify = pipeline.classifier.classify
    original_create = pipeline._create_task
    original_event = db.log_event

    def fail_classify(mail):
        if failure == "crash":
            raise KeyboardInterrupt("interrupted after email storage")
        raise RuntimeError("classification failed")

    def fail_create(*args):
        original_create(*args)
        raise RuntimeError("task processing failed after insert")

    def fail_event(*args, **kwargs):
        original_event(*args, **kwargs)
        raise RuntimeError("audit failed after insert")

    if failure in ("classifier", "crash", "legacy"):
        monkeypatch.setattr(pipeline.classifier, "classify", fail_classify)
    elif failure == "task":
        monkeypatch.setattr(pipeline, "_create_task", fail_create)
    else:
        monkeypatch.setattr(db, "log_event", fail_event)
    with pytest.raises(KeyboardInterrupt if failure == "crash" else RuntimeError):
        pipeline.ingest_raw(raw)
    row = conn.execute("SELECT * FROM emails").fetchone()
    assert row["processed_at"] is None
    assert bool(row["error"]) == (failure != "crash")
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0] == 0
    email_id = row["id"]

    if failure == "legacy":
        # Reproduce a genuine pre-recovery historical record.
        with conn:
            conn.execute(
                "UPDATE emails SET processed_at=?, "
                "recovery_version=0, recovery_state=NULL, "
                "attempt_count=0, last_attempt_at=NULL, "
                "next_retry_at=NULL, error_code=NULL, "
                "to_json=NULL, cc_json=NULL, "
                "delivered_to_json=NULL, attachments_json=NULL, "
                "is_automated=NULL WHERE id=?",
                (db.now(), email_id),
            )

        historical = conn.execute(
            "SELECT * FROM emails WHERE id=?",
            (email_id,),
        ).fetchone()

        assert historical["recovery_version"] == 0
        assert historical["processed_at"] is not None
        assert historical["error"] is not None
        assert historical["recovery_state"] is None
    monkeypatch.setattr(pipeline.classifier, "classify", original_classify)
    monkeypatch.setattr(pipeline, "_create_task", original_create)
    monkeypatch.setattr(db, "log_event", original_event)
    # Recreate the pipeline to model restart with only persisted state.
    resumed = Pipeline(conn, pipeline.cfg, pipeline.dir, pipeline.classifier)

    if failure == "crash":
        reservation = conn.execute(
            "SELECT * FROM email_processing_reservations "
            "WHERE email_id=?",
            (email_id,),
        ).fetchone()

        assert reservation is not None
        assert reservation["reservation_token"]
        assert reservation["expires_at"]

        with monkeypatch.context() as guard:
            guard.setattr(
                resumed.classifier,
                "classify",
                lambda mail: pytest.fail(
                    "Reserved email reached classification"
                ),
            )

            deferred = assert_deferred(
                resumed, conn, raw, email_id,
                "ALREADY_RESERVED",
            )

            assert deferred.next_retry_at == (
                reservation["expires_at"]
            )

        retry_clock.advance_to(
            reservation["expires_at"]
        )

    elif failure != "legacy":
        assert reservation_row(
            conn, email_id
        ) is None

        retry_at = row["next_retry_at"]
        assert retry_at is not None

        with monkeypatch.context() as guard:
            guard.setattr(
                resumed.classifier,
                "classify",
                lambda mail: pytest.fail(
                    "Early retry reached classification"
                ),
            )

            deferred = assert_deferred(
                resumed, conn, raw, email_id,
                "RETRY_NOT_DUE",
            )

            assert deferred.next_retry_at == retry_at

        advance_retry(
            retry_clock, conn, email_id
        )

    else:
        assert reservation_row(
            conn, email_id
        ) is None

    assert len(resumed.ingest_raw(raw)) == 1

    assert conn.execute(
        "SELECT COUNT(*) FROM email_processing_reservations "
        "WHERE email_id=?",
        (email_id,),
    ).fetchone()[0] == 0
    assert resumed.ingest_raw(raw) == []
    assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0] == 1
    row = conn.execute("SELECT processed_at, error FROM emails").fetchone()
    assert row["processed_at"] and row["error"] is None


def test_competing_retries_create_one_task_and_event(processing):
    cfg, conn, pipeline, raw = processing

    entered = threading.Event()
    release = threading.Event()

    calls = []
    calls_lock = threading.Lock()

    def ingest():
        connection = db.connect(
            cfg["database"],
            initialize=False,
        )

        classifier = RuleClassifier(pipeline.dir)
        classify = classifier.classify

        def synchronized(mail):
            with calls_lock:
                calls.append(mail.message_id)

            entered.set()

            assert release.wait(timeout=30), (
                "Classifier release timed out"
            )

            return classify(mail)

        classifier.classify = synchronized

        try:
            worker = Pipeline(
                connection,
                cfg,
                pipeline.dir,
                classifier,
            )

            try:
                return worker.ingest_raw(raw)

            except ProcessingDeferredError as exc:
                return exc.reason

        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(ingest)

        try:
            assert entered.wait(timeout=10), (
                "First classifier did not start"
            )

            second = workers.submit(ingest)

            assert second.result(timeout=10) == (
                "ALREADY_RESERVED"
            )

            with calls_lock:
                assert len(calls) == 1

            assert conn.execute(
                "SELECT COUNT(*) FROM tasks"
            ).fetchone()[0] == 0

            assert conn.execute(
                "SELECT COUNT(*) FROM task_events"
            ).fetchone()[0] == 0

            assert conn.execute(
                "SELECT COUNT(*) "
                "FROM email_processing_reservations"
            ).fetchone()[0] == 1

        finally:
            release.set()

        assert len(first.result(timeout=10)) == 1

    assert len(calls) == 1

    def reject_reclassification(mail):
        pytest.fail(
            "Completed email reached classification again"
        )

    pipeline.classifier.classify = reject_reclassification

    assert pipeline.ingest_raw(raw) == []

    assert conn.execute(
        "SELECT COUNT(*) FROM emails"
    ).fetchone()[0] == 1

    assert conn.execute(
        "SELECT COUNT(*) FROM tasks"
    ).fetchone()[0] == 1

    assert conn.execute(
        "SELECT COUNT(*) FROM task_events"
    ).fetchone()[0] == 1

    assert conn.execute(
        "SELECT COUNT(*) "
        "FROM email_processing_reservations"
    ).fetchone()[0] == 0


def test_completion_and_audit_roll_back_together_then_retry(processing, monkeypatch, retry_clock):
    _, conn, pipeline, _ = processing
    raw = make("client@c.com", "it@avemel.com", "VPN", "Can you set up VPN access?",
               headers={"Message-ID": "<vpn@c>"})
    [tid] = pipeline.ingest_raw(raw)
    reply = make("johan@avemel.com", "client@c.com", "Re: VPN", "All done, VPN is set up.",
                 headers={"Message-ID": "<vpn-done@c>", "References": "<vpn@c>"})
    log_event = db.log_event

    def fail_event(*args, **kwargs):
        log_event(*args, **kwargs)
        raise RuntimeError("completion audit failed")

    monkeypatch.setattr(db, "log_event", fail_event)
    with pytest.raises(RuntimeError, match="completion audit failed"):
        pipeline.ingest_raw(reply)
    assert conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "open"
    assert [r[0] for r in conn.execute("SELECT action FROM task_events")] == ["created"]
    monkeypatch.setattr(db, "log_event", log_event)

    email_id = conn.execute(
        "SELECT id FROM emails WHERE message_id=?",
        ("<vpn-done@c>",),
    ).fetchone()[0]

    assert reservation_row(
        conn, email_id
    ) is None

    with monkeypatch.context() as guard:
        guard.setattr(
            pipeline.classifier,
            "classify",
            lambda mail: pytest.fail(
                "Early completion retry reached classification"
            ),
        )

        assert_deferred(
            pipeline, conn, reply, email_id,
            "RETRY_NOT_DUE",
        )

    assert conn.execute(
        "SELECT status FROM tasks WHERE id=?",
        (tid,),
    ).fetchone()[0] == "open"

    advance_retry(
        retry_clock, conn, email_id
    )

    assert pipeline.ingest_raw(reply) == []

    assert reservation_row(
        conn, email_id
    ) is None
    assert pipeline.ingest_raw(reply) == []
    assert conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "done"
    assert [r[0] for r in conn.execute("SELECT action FROM task_events ORDER BY id")] == ["created", "completed"]


@pytest.mark.parametrize("interruption", ["after_ack", "processing_failure", "page_failure"])
@pytest.mark.parametrize("folder,field", [("inbox", "receivedDateTime"), ("sentitems", "sentDateTime")])
def test_equal_timestamp_pages_recover_after_interruption(processing, monkeypatch, interruption, folder, field, retry_clock):
    cfg, conn, pipeline, _ = processing
    monkeypatch.setenv("RETRY_GRAPH_SECRET", "offline-secret")
    timestamp = "2099-01-01T08:00:00Z"
    messages = {
        str(i): make("client@c.com", "sipho@avemel.com", "Invoice", "Please send the invoice.",
                     headers={"Message-ID": f"<page-{i}@c>"})
        for i in range(3)
    }
    fail_page = interruption == "page_failure"
    page_calls = []
    mailbox = "sipho@avemel.com"
    next_url = (f"https://graph.microsoft.com/v1.0/users/{mailbox}/mailFolders/{folder}/"
                "messages/delta?$skiptoken=retry-page-2")
    delta_url = (f"https://graph.microsoft.com/v1.0/users/{mailbox}/mailFolders/{folder}/"
                 "messages/delta?$deltatoken=retry-final")

    def handler(request):
        nonlocal fail_page
        if "oauth2/v2.0/token" in str(request.url):
            return httpx.Response(200, json={"access_token": "offline"})
        assert request.method == "GET"
        if request.url.path.endswith("/$value"):
            return httpx.Response(200, content=messages[request.url.path.split("/")[-2]])
        page_calls.append(str(request.url))
        if request.url.params.get("$skiptoken"):
            if fail_page:
                fail_page = False
                return httpx.Response(503)
            return httpx.Response(200, json={"value": [
                {"id": "2", field: "2099-01-01T09:00:00Z"}],
                "@odata.deltaLink": delta_url})
        if request.url.params.get("$deltatoken"):
            return httpx.Response(200, json={"value": [], "@odata.deltaLink": delta_url})
        return httpx.Response(200, json={
            "value": [{"id": "0", field: timestamp},
                      {"id": "1", field: timestamp}],
            "@odata.nextLink": next_url})

    graph_cfg = {"tenant_id": "11111111-2222-3333-4444-555555555555", "client_id": "offline", "client_secret_env": "RETRY_GRAPH_SECRET",
                 "folders": [folder]}

    def source(*args):
        return GraphMailboxesSource(graph_cfg, conn, ["sipho@avemel.com"], httpx.MockTransport(handler))

    monkeypatch.setattr(cli, "build_source", source)
    classify = pipeline.classifier.classify
    failed = False

    def fail_second(mail):
        nonlocal failed
        if mail.message_id == "<page-1@c>" and not failed:
            failed = True
            raise RuntimeError("transient classification failure")
        return classify(mail)

    if interruption == "after_ack":
        stream = source().fetch_delta_pages()
        pipeline.store_graph_delta_page(next(stream))
        stream.close()  # Page storage and cursor commit precede classification.
        assert cli.poll_once(cfg, pipeline) == 3
    else:
        if interruption == "processing_failure":
            monkeypatch.setattr(pipeline.classifier, "classify", fail_second)
        expected_first = 2
        assert cli.poll_once(cfg, pipeline) == expected_first
    state = conn.execute("SELECT state_kind,cursor_url FROM graph_delta_cursors").fetchone()
    assert state is not None
    if interruption == "page_failure":
        assert state[0] == "NEXT" and state[1] == next_url
    else:
        assert state[0] == "DELTA" and state[1] == delta_url
    expected_tasks = 3 if interruption == "after_ack" else 2
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == expected_tasks
    if interruption == "processing_failure":
        email_id = conn.execute(
            "SELECT id FROM emails WHERE message_id=?",
            ("<page-1@c>",),
        ).fetchone()[0]

        before = tuple(conn.execute(
            "SELECT * FROM emails WHERE id=?",
            (email_id,),
        ).fetchone())

        assert reservation_row(
            conn, email_id
        ) is None

        # Page acknowledgement is independent of retry timing.
        with monkeypatch.context() as guard:
            guard.setattr(
                pipeline.classifier,
                "classify",
                lambda mail: pytest.fail(
                    "Early polling retry reached classification"
                ),
            )

            assert cli.poll_once(cfg, pipeline) == 0

        assert tuple(conn.execute(
            "SELECT * FROM emails WHERE id=?",
            (email_id,),
        ).fetchone()) == before

        assert conn.execute(
            "SELECT COUNT(*) FROM tasks"
        ).fetchone()[0] == 2

        assert conn.execute(
            "SELECT COUNT(*) FROM task_events"
        ).fetchone()[0] == 2

        assert conn.execute("SELECT state_kind FROM graph_delta_cursors").fetchone()[0] == "DELTA"

        advance_retry(
            retry_clock, conn, email_id
        )

    if interruption == "processing_failure":
        assert cli.poll_once(cfg, pipeline) == 1
    elif interruption == "page_failure":
        assert cli.poll_once(cfg, pipeline) == 1
    else:
        assert cli.poll_once(cfg, pipeline) == 0

    assert conn.execute(
        "SELECT COUNT(*) "
        "FROM email_processing_reservations"
    ).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM emails WHERE processed_at IS NULL OR error IS NOT NULL").fetchone()[0] == 0
    assert conn.execute("SELECT state_kind FROM graph_delta_cursors").fetchone()[0] == "DELTA"
    assert any("$skiptoken" in url for url in page_calls)


def test_first_unacknowledged_poll_keeps_backfill_boundary(processing, monkeypatch):
    _, conn, _, raw = processing
    monkeypatch.setenv("RETRY_GRAPH_SECRET", "offline-secret")

    def handler(request):
        if "oauth2/v2.0/token" in str(request.url):
            return httpx.Response(200, json={"access_token": "offline"})
        if request.url.path.endswith("/$value"):
            return httpx.Response(200, content=raw)
        return httpx.Response(200, json={"value": [{"id": "first", "receivedDateTime": "2099-01-01T00:00:00Z"}]})

    cfg = {"tenant_id": "offline", "client_id": "offline", "client_secret_env": "RETRY_GRAPH_SECRET",
           "folders": ["inbox"]}
    source = GraphMailboxesSource(cfg, conn, ["sipho@avemel.com"], httpx.MockTransport(handler))
    assert [item[0] for item in source.fetch()] == [raw]  # no acknowledgement
    since = conn.execute("SELECT last_seen FROM mail_cursors").fetchone()[0]
    assert source._cursor("sipho@avemel.com", "inbox") == since


def test_nonactionable_success_is_deduplicated(processing, monkeypatch):
    _, conn, pipeline, _ = processing
    raw = make("news@shop.com", "info@avemel.com", "Sale", "Special offers",
               headers={"Message-ID": "<newsletter@c>", "List-Unsubscribe": "<mailto:unsubscribe@shop.com>"})
    assert pipeline.ingest_raw(raw) == []
    monkeypatch.setattr(pipeline.classifier, "classify", lambda mail: pytest.fail("completed message reclassified"))
    assert pipeline.ingest_raw(raw) == []
    assert conn.execute("SELECT processed_at FROM emails").fetchone()[0]
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
