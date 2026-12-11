"""Offline integration coverage for Graph delta page ingestion."""
from __future__ import annotations

import json
import hashlib
from datetime import datetime, timedelta

import httpx
import pytest

from mailtracker import db
from mailtracker.__main__ import poll_once
from mailtracker.classifier import AIClassificationError, Directory, RuleClassifier
from mailtracker.config import load_config, load_staff
from mailtracker.graph_delta_cursor import load_tenant_cursor_state
from mailtracker.pipeline import Pipeline
from mailtracker.sources import GraphMailboxesSource
from test_tracker import ROOT, make

TENANT = "11111111-2222-3333-4444-555555555555"
MAILBOX = "sipho@avemel.com"
FOLDER = "inbox"
RAW_A = make("client@example.test", MAILBOX, "Invoice", "Please send the invoice.",
             headers={"Message-ID": "<same@example.test>"})
RAW_B = make("client@example.test", MAILBOX, "Invoice", "Please send the invoice.",
             headers={"Message-ID": "<same@example.test>"})
DELTA_URL = ("https://graph.microsoft.com/v1.0/users/sipho@avemel.com/mailFolders/inbox/"
             "messages/delta?$deltatoken=opaque%2Bfinal")


@pytest.fixture
def graph_env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_INGEST_TEST_SECRET", "synthetic-only")
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["environment"] = "development"
    cfg["mail_source"] = "graph_mailboxes"
    cfg["graph"].update({
        "tenant_id": TENANT,
        "client_id": "synthetic-client",
        "client_secret_env": "GRAPH_INGEST_TEST_SECRET",
        "folders": [FOLDER],
        "domains": ["avemel.com"],
        "extra_mailboxes": [],
        "sync_out_of_office": False,
    })
    staff = load_staff(ROOT / "staff.example.yaml")
    conn = db.connect(str(tmp_path / "graph-delta.db"))
    db.sync_staff(conn, staff)
    directory = Directory(staff)
    pipeline = Pipeline(conn, cfg, directory, RuleClassifier(directory))
    yield cfg, conn, pipeline
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def _install_source(monkeypatch, cfg, conn, handler):
    transport = httpx.MockTransport(handler)
    source = GraphMailboxesSource(cfg["graph"], conn, [MAILBOX], transport)
    monkeypatch.setattr("mailtracker.__main__.build_source", lambda *args: source)
    return source


def test_page_storage_and_exact_delta_cursor_are_atomic_and_idempotent(graph_env, monkeypatch):
    cfg, conn, pipeline = graph_env
    calls = []
    messages = {"A": RAW_A, "B": RAW_B}
    next_url = ("https://graph.microsoft.com/v1.0/users/sipho@avemel.com/mailFolders/inbox/"
                "messages/delta?$skiptoken=opaque%2Bpage")

    def handler(request):
        calls.append(request)
        if request.url.path.endswith("/oauth2/v2.0/token"):
            return httpx.Response(200, json={"access_token": "offline"})
        assert request.headers.get("Prefer") == 'IdType="ImmutableId"'
        if request.url.path.endswith("/$value"):
            message_id = request.url.path.split("/messages/")[-1].split("/")[0]
            return httpx.Response(200, content=messages[message_id])
        if request.url.params.get("$skiptoken"):
            return httpx.Response(200, json={
                "value": [{"id": "B", "internetMessageId": "<same@example.test>",
                           "receivedDateTime": "2099-01-01T09:00:00Z"}],
                "@odata.deltaLink": DELTA_URL,
            })
        assert request.url.path.endswith("/messages/delta")
        assert "$filter" not in request.url.params
        assert "sentDateTime" in request.url.params.get("$select", "")
        return httpx.Response(200, json={
            "value": [{"id": "A", "internetMessageId": "<same@example.test>",
                       "receivedDateTime": "2099-01-01T08:00:00Z"}],
            "@odata.nextLink": next_url,
        })

    _install_source(monkeypatch, cfg, conn, handler)
    assert poll_once(cfg, pipeline) == 1
    state = load_tenant_cursor_state(conn, TENANT, MAILBOX, FOLDER)
    assert state.cursor_url == DELTA_URL
    assert state.state_kind.value == "DELTA" and state.revision == 2
    assert [r[0] for r in conn.execute("SELECT status FROM source_messages ORDER BY graph_item_id")] == [
        "STORED", "STORED",
    ]
    assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    assert any(str(call.url) == next_url for call in calls)
    assert all(call.headers.get("Prefer") == 'IdType="ImmutableId"' for call in calls if call.url.host == "graph.microsoft.com")


def test_tenant_and_folder_scopes_remain_isolated_with_existing_message_id_dedup(graph_env, monkeypatch):
    cfg, conn, pipeline = graph_env
    folders = ["inbox", "sentitems"]
    tenants = [TENANT, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"]

    for tenant in tenants:
        graph_cfg = {**cfg["graph"], "tenant_id": tenant, "folders": folders}

        def handler(request):
            if request.url.path.endswith("/oauth2/v2.0/token"):
                return httpx.Response(200, json={"access_token": "offline"})
            if request.url.path.endswith("/$value"):
                return httpx.Response(200, content=RAW_A)
            folder = request.url.path.split("/mailFolders/")[-1].split("/")[0]
            return httpx.Response(200, json={
                "value": [{"id": "same-graph-id", "internetMessageId": "<same@example.test>",
                           "receivedDateTime": "2099-01-01T08:00:00Z"}],
                "@odata.deltaLink": (f"https://graph.microsoft.com/v1.0/users/{MAILBOX}/mailFolders/{folder}/"
                                     f"messages/delta?$deltatoken={tenant}-{folder}"),
            })

        source = GraphMailboxesSource(graph_cfg, conn, [MAILBOX], httpx.MockTransport(handler))
        for page in source.fetch_delta_pages():
            pipeline.store_graph_delta_page(page)

    assert conn.execute("SELECT COUNT(*) FROM graph_delta_cursors").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM source_messages").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 1
    assert pipeline.process_due_stored_emails() == 1
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1


def test_classifier_failure_does_not_block_durable_delta_ingestion(graph_env, monkeypatch):
    cfg, conn, pipeline = graph_env
    raw_by_id = {"A": RAW_A}

    def handler(request):
        if request.url.path.endswith("/oauth2/v2.0/token"):
            return httpx.Response(200, json={"access_token": "offline"})
        if request.url.path.endswith("/$value"):
            return httpx.Response(200, content=raw_by_id[request.url.path.split("/messages/")[-1].split("/")[0]])
        return httpx.Response(200, json={
            "value": [{"id": "A", "internetMessageId": "<same@example.test>",
                       "receivedDateTime": "2099-01-01T08:00:00Z"}],
            "@odata.deltaLink": DELTA_URL,
        })

    monkeypatch.setattr(pipeline.classifier, "classify",
                        lambda mail: (_ for _ in ()).throw(AIClassificationError("AI_CIRCUIT_OPEN")))
    _install_source(monkeypatch, cfg, conn, handler)
    assert poll_once(cfg, pipeline) == 0
    assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 1
    assert load_tenant_cursor_state(conn, TENANT, MAILBOX, FOLDER).cursor_url == DELTA_URL
    assert conn.execute("SELECT COUNT(*) FROM source_messages WHERE status='STORED'").fetchone()[0] == 1
    assert conn.execute("SELECT recovery_state FROM emails").fetchone()[0] == "RETRY_WAIT"


@pytest.mark.parametrize("failure,error_code", [("missing", "SOURCE_ITEM_UNAVAILABLE"),
                                                   ("malformed", "MIME_PARSE_FAILED")])
def test_unrecoverable_items_are_quarantined_and_audited(graph_env, monkeypatch, failure, error_code):
    cfg, conn, pipeline = graph_env

    def handler(request):
        if request.url.path.endswith("/oauth2/v2.0/token"):
            return httpx.Response(200, json={"access_token": "offline"})
        if request.url.path.endswith("/$value"):
            if failure == "missing":
                return httpx.Response(404)
            return httpx.Response(200, content=b"\xff\xffnot-rfc822\x00")
        return httpx.Response(200, json={
            "value": [{"id": "bad-A", "internetMessageId": "<bad@example.test>",
                       "receivedDateTime": "2099-01-01T08:00:00Z"}],
            "@odata.deltaLink": DELTA_URL,
        })

    _install_source(monkeypatch, cfg, conn, handler)
    if failure == "malformed":
        def invalid_mime(_raw):
            raise ValueError("synthetic parser failure")
        monkeypatch.setattr("mailtracker.pipeline.parse_message", invalid_mime)
    assert poll_once(cfg, pipeline) == 0
    q = conn.execute("SELECT error_code,raw_mime FROM email_quarantine").fetchone()
    assert q[0] == error_code
    assert (q[1] is None) is (failure == "missing")
    assert conn.execute("SELECT status FROM source_messages").fetchone()[0] == "QUARANTINED"
    assert tuple(conn.execute("SELECT action,reason_code FROM quarantine_events").fetchone()) == ("CREATED", error_code)
    assert load_tenant_cursor_state(conn, TENANT, MAILBOX, FOLDER).cursor_url == DELTA_URL


def test_old_resync_records_are_ignored_and_cutoff_is_preserved(graph_env, monkeypatch):
    cfg, conn, pipeline = graph_env
    from mailtracker.graph_delta_cursor import (
        CursorKind, compare_and_swap_tenant_cursor_in_transaction,
        load_tenant_cursor_state,
    )

    def handler(request):
        if request.url.path.endswith("/oauth2/v2.0/token"):
            return httpx.Response(200, json={"access_token": "offline"})
        if request.url.path.endswith("/$value"):
            pytest.fail("Pre-cutoff records should not be downloaded or classified")
        return httpx.Response(410 if request.url.params.get("$deltatoken") else 200,
                              json={"value": [{"id": "historic", "receivedDateTime": "2000-01-01T00:00:00Z"}],
                                    "@odata.deltaLink": DELTA_URL})

    source = _install_source(monkeypatch, cfg, conn, handler)
    # First initialize at the configured cutoff, then persist an expired token.
    state = source._ensure_tenant_cursor(TENANT, MAILBOX, FOLDER)
    cutoff = state.initial_cutoff_utc
    conn.execute("BEGIN IMMEDIATE")
    compare_and_swap_tenant_cursor_in_transaction(
        conn, TENANT, MAILBOX, FOLDER, expected_revision=0,
        new_state=CursorKind.DELTA, cursor_url=DELTA_URL,
    )
    conn.commit()
    assert poll_once(cfg, pipeline) == 0
    state = load_tenant_cursor_state(conn, TENANT, MAILBOX, FOLDER)
    assert state.initial_cutoff_utc == cutoff
    assert state.resync_generation == 1
    assert conn.execute("SELECT status FROM source_messages WHERE graph_item_id='historic'").fetchone()[0] == "IGNORED"
    assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 0


def test_transient_page_failure_does_not_advance_cursor_or_store_partial_page(graph_env, monkeypatch):
    cfg, conn, pipeline = graph_env

    def handler(request):
        if request.url.path.endswith("/oauth2/v2.0/token"):
            return httpx.Response(200, json={"access_token": "offline"})
        if request.url.path.endswith("/$value"):
            return httpx.Response(200, content=RAW_A)
        return httpx.Response(503, text=json.dumps({"error": "private diagnostic"}))

    _install_source(monkeypatch, cfg, conn, handler)
    assert poll_once(cfg, pipeline) == 0
    state = load_tenant_cursor_state(conn, TENANT, MAILBOX, FOLDER)
    assert state.revision == 0 and state.state_kind.value == "INITIAL"
    assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM source_messages").fetchone()[0] == 0


def test_failure_during_page_storage_rolls_back_all_items_and_cursor(graph_env, monkeypatch):
    cfg, conn, pipeline = graph_env
    raw_by_id = {"A": RAW_A, "B": RAW_B}

    def handler(request):
        if request.url.path.endswith("/oauth2/v2.0/token"):
            return httpx.Response(200, json={"access_token": "offline"})
        if request.url.path.endswith("/$value"):
            message_id = request.url.path.split("/messages/")[-1].split("/")[0]
            return httpx.Response(200, content=raw_by_id[message_id])
        return httpx.Response(200, json={
            "value": [
                {"id": "A", "internetMessageId": "<same@example.test>",
                 "receivedDateTime": "2099-01-01T08:00:00Z"},
                {"id": "B", "internetMessageId": "<same@example.test>",
                 "receivedDateTime": "2099-01-01T08:00:01Z"},
            ], "@odata.deltaLink": DELTA_URL,
        })

    _install_source(monkeypatch, cfg, conn, handler)
    original = pipeline.store_email_in_transaction
    calls = 0

    def fail_second(mail):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("synthetic storage interruption")
        return original(mail)

    monkeypatch.setattr(pipeline, "store_email_in_transaction", fail_second)
    assert poll_once(cfg, pipeline) == 0
    state = load_tenant_cursor_state(conn, TENANT, MAILBOX, FOLDER)
    assert state.revision == 0 and state.state_kind.value == "INITIAL"
    assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM source_messages").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM email_quarantine").fetchone()[0] == 0


def test_oversized_message_is_quarantined_without_retaining_payload(graph_env, monkeypatch):
    cfg, conn, pipeline = graph_env
    oversized = b"x" * (5 * 1024 * 1024 + 1)

    def handler(request):
        if request.url.path.endswith("/oauth2/v2.0/token"):
            return httpx.Response(200, json={"access_token": "offline"})
        if request.url.path.endswith("/$value"):
            return httpx.Response(200, content=oversized)
        return httpx.Response(200, json={
            "value": [{"id": "large", "internetMessageId": "<large@example.test>",
                       "receivedDateTime": "2099-01-01T08:00:00Z"}],
            "@odata.deltaLink": DELTA_URL,
        })

    _install_source(monkeypatch, cfg, conn, handler)
    assert poll_once(cfg, pipeline) == 0
    row = conn.execute("SELECT error_code,raw_mime,raw_size FROM email_quarantine").fetchone()
    assert tuple(row) == ("SOURCE_PAYLOAD_TOO_LARGE", None, None)
    assert load_tenant_cursor_state(conn, TENANT, MAILBOX, FOLDER).cursor_url == DELTA_URL


def test_invalid_continuation_url_never_persists_or_advances(graph_env, monkeypatch):
    cfg, conn, pipeline = graph_env
    raw_by_id = {"A": RAW_A}

    def handler(request):
        if request.url.path.endswith("/oauth2/v2.0/token"):
            return httpx.Response(200, json={"access_token": "offline"})
        if request.url.path.endswith("/$value"):
            return httpx.Response(200, content=raw_by_id["A"])
        return httpx.Response(200, json={
            "value": [{"id": "A", "internetMessageId": "<same@example.test>",
                       "receivedDateTime": "2099-01-01T08:00:00Z"}],
            "@odata.nextLink": "https://graph.microsoft.com.evil.test/v1.0/opaque-token",
        })

    _install_source(monkeypatch, cfg, conn, handler)
    assert poll_once(cfg, pipeline) == 0
    state = load_tenant_cursor_state(conn, TENANT, MAILBOX, FOLDER)
    assert state.revision == 0 and state.state_kind.value == "INITIAL"
    assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM source_messages").fetchone()[0] == 0


def test_development_raw_retention_is_bounded_and_audited(graph_env):
    _, conn, pipeline = graph_env
    raw = b"synthetic quarantined content"
    seen = (datetime.now() - timedelta(days=8)).isoformat(sep=" ")
    conn.execute(
        "INSERT INTO email_quarantine(tenant,mailbox,folder,graph_item_id,error_code,"
        "first_seen_at,last_seen_at,raw_mime,raw_sha256,raw_size) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (TENANT, MAILBOX, FOLDER, "retention-item", "MIME_PARSE_FAILED", seen, seen,
         raw, hashlib.sha256(raw).hexdigest(), len(raw)),
    )
    conn.commit()
    assert pipeline.expire_graph_quarantine_raw() == 1
    assert pipeline.expire_graph_quarantine_raw() == 0
    assert tuple(conn.execute("SELECT raw_mime,raw_sha256,raw_size FROM email_quarantine").fetchone()) == (None, None, None)
    assert tuple(conn.execute("SELECT action,reason_code FROM quarantine_events").fetchone()) == (
        "RAW_EXPIRED", "CONTENT_UNAVAILABLE",
    )

