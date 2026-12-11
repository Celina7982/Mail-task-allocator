from __future__ import annotations

import importlib.util
import json
import time
from email.message import EmailMessage
from pathlib import Path

import httpx
import pytest

from mailtracker import db
from mailtracker.classifier import Directory
from mailtracker.pipeline import Pipeline
from mailtracker.sources import GraphMailboxesSource
from test_graph_delta_ingestion import graph_env
from test_tracker import make

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "crm_delta_validation", ROOT / "scripts" / "validate_crm_delta.py"
)
validation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(validation)


def test_metadata_discovery_finds_only_exact_test_subjects_without_mime():
    run_id = "synthetic-run"
    subjects = {
        "incoming": f"Avemel validation {run_id} INCOMING",
        "outgoing": f"Avemel validation {run_id} OUTGOING",
    }
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.host == "graph.microsoft.com"
        assert "/users/crm@avemel.com/mailFolders/inbox/messages" in request.url.path
        return httpx.Response(200, json={"value": [
            {"id": "unrelated", "internetMessageId": "<unrelated@x>",
             "subject": "Ordinary correspondence", "receivedDateTime": "2026-12-01T00:00:00Z"},
            {"id": "in-id", "internetMessageId": "<in@x>",
             "subject": subjects["incoming"], "receivedDateTime": "2026-12-02T00:00:00Z"},
            {"id": "out-id", "internetMessageId": "<out@x>",
             "subject": subjects["outgoing"], "receivedDateTime": "2026-12-02T00:00:01Z"},
        ]})

    transport = validation.ScopedTransport({}, time.monotonic(), httpx.MockTransport(handler))
    try:
        with httpx.Client(transport=transport) as client:
            client.headers["Prefer"] = 'IdType="ImmutableId"'
            found = validation.discover(
                client, run_id, validation.datetime(2026, 12, 1, tzinfo=validation.timezone.utc)
            )
        assert set(found) == {"incoming", "outgoing"}
        assert {item["id"] for item in found.values()} == {"in-id", "out-id"}
        assert all(not request.url.path.endswith("/$value") for request in requests)
        assert requests[0].url.params["$filter"] == (
            "subject eq 'Avemel validation synthetic-run INCOMING' or "
            "subject eq 'Avemel validation synthetic-run OUTGOING'"
        )
        assert "$orderby" not in requests[0].url.params
    finally:
        transport.shutdown()


def test_existing_marker_discovery_omits_time_filter_and_matches_exact_subjects():
    marker = "4de21691148f41c2a325bc9d0385bfcc"
    subjects = {
        "incoming": f"Avemel validation {marker} INCOMING",
        "outgoing": f"Avemel validation {marker} OUTGOING",
    }
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.path == (
            "/v1.0/users/crm@avemel.com/mailFolders/inbox/messages"
        )
        return httpx.Response(200, json={"value": [
            {"id": "unrelated", "internetMessageId": "<unrelated@x>",
             "subject": subjects["incoming"] + " altered",
             "receivedDateTime": "2026-01-01T00:00:00Z"},
            {"id": "incoming-id", "internetMessageId": "<incoming@x>",
             "subject": subjects["incoming"], "receivedDateTime": "2026-01-01T00:00:00Z"},
            {"id": "outgoing-id", "internetMessageId": "<outgoing@x>",
             "subject": subjects["outgoing"], "receivedDateTime": "2026-01-01T00:01:00Z"},
        ]})

    transport = validation.ScopedTransport({}, time.monotonic(), httpx.MockTransport(handler))
    try:
        with httpx.Client(transport=transport) as client:
            client.headers["Prefer"] = 'IdType="ImmutableId"'
            found = validation.discover(client, marker, None)
        assert {kind: row["id"] for kind, row in found.items()} == {
            "incoming": "incoming-id", "outgoing": "outgoing-id"
        }
        assert "subject eq 'Avemel validation 4de21691148f41c2a325bc9d0385bfcc INCOMING'" in requests[0].url.params["$filter"]
        assert "receivedDateTime ge" not in requests[0].url.params["$filter"]
        assert requests[0].url.params["$top"] == "50"
        assert transport.mime_ids == []
    finally:
        transport.shutdown()


def test_discovery_accepts_encoded_crm_at_in_scoped_continuation():
    marker = "encoded-continuation"
    page_two = ("https://graph.microsoft.com/v1.0/users/crm%40avemel.com/"
                "mailFolders/inbox/messages?$skiptoken=opaque")
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, json={
                "value": [], "@odata.nextLink": page_two,
            })
        return httpx.Response(200, json={"value": [
            {"id": "in-id", "internetMessageId": "<in@x>",
             "subject": f"Avemel validation {marker} INCOMING",
             "receivedDateTime": "2026-12-01T00:00:00Z"},
            {"id": "out-id", "internetMessageId": "<out@x>",
             "subject": f"Avemel validation {marker} OUTGOING",
             "receivedDateTime": "2026-12-01T00:00:01Z"},
        ]})

    transport = validation.ScopedTransport({}, time.monotonic(), httpx.MockTransport(handler))
    try:
        with httpx.Client(transport=transport) as client:
            client.headers["Prefer"] = 'IdType="ImmutableId"'
            found = validation.discover(client, marker, None)
        assert {kind: row["id"] for kind, row in found.items()} == {
            "incoming": "in-id", "outgoing": "out-id"
        }
        assert len(requests) == 2
        assert requests[1].url.path == "/v1.0/users/crm@avemel.com/mailFolders/inbox/messages"
    finally:
        transport.shutdown()


@pytest.mark.parametrize("route", [
    "/v1.0/users/trusted-mailbox-id/mailFolders/trusted-inbox-id/messages?$skiptoken=opaque",
    "/v1.0/users/trusted-mailbox-id/mailFolders('trusted-inbox-id')/messages?$skiptoken=opaque",
    "/v1.0/users/trusted-mailbox-id/mailFolders/inbox/messages?$skiptoken=opaque",
    "/v1.0/users('trusted-mailbox-id')/mailFolders('trusted-inbox-id')/messages?$skiptoken=opaque",
])
def test_discovery_accepts_only_resolved_keyed_mailbox_and_inbox_ids(route):
    marker = "trusted-keyed-route"
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, json={"value": [], "@odata.nextLink":
                                             "https://graph.microsoft.com" + route})
        return httpx.Response(200, json={"value": [
            {"id": "i", "internetMessageId": "<i@x>",
             "subject": f"Avemel validation {marker} INCOMING",
             "receivedDateTime": "2026-12-01T00:00:00Z"},
            {"id": "o", "internetMessageId": "<o@x>",
             "subject": f"Avemel validation {marker} OUTGOING",
             "receivedDateTime": "2026-12-01T00:00:01Z"},
        ]})

    transport = validation.ScopedTransport({}, time.monotonic(), httpx.MockTransport(handler))
    transport.trusted_mailbox_ids = {"trusted-mailbox-id"}
    transport.trusted_folder_ids = {"trusted-inbox-id"}
    try:
        with httpx.Client(transport=transport) as client:
            client.headers["Prefer"] = 'IdType="ImmutableId"'
            found = validation.discover(client, marker, None,
                                        "trusted-mailbox-id", "trusted-inbox-id")
        assert set(found) == {"incoming", "outgoing"}
        assert str(requests[1].url) == "https://graph.microsoft.com" + route
    finally:
        transport.shutdown()


@pytest.mark.parametrize("route", [
    "/v1.0/users/other-mailbox-id/mailFolders('trusted-inbox-id')/messages?$skiptoken=x",
    "/v1.0/users/trusted-mailbox-id/mailFolders('other-folder-id')/messages?$skiptoken=x",
])
def test_discovery_rejects_unresolved_mailbox_or_folder_ids(route):
    def handler(request):
        return httpx.Response(200, json={"value": [], "@odata.nextLink":
                                         "https://graph.microsoft.com" + route})

    transport = validation.ScopedTransport({}, time.monotonic(), httpx.MockTransport(handler))
    try:
        with httpx.Client(transport=transport) as client:
            client.headers["Prefer"] = 'IdType="ImmutableId"'
            with pytest.raises(validation.StopValidation, match="Metadata continuation rejected:"):
                validation.discover(client, "scope-check", None,
                                    "trusted-mailbox-id", "trusted-inbox-id")
    finally:
        transport.shutdown()


def test_resolve_crm_inbox_ids_uses_read_only_inbox_response_without_context():
    requests = []

    def handler(request):
        requests.append(request)
        assert request.url.path.endswith("/users/crm@avemel.com/mailFolders/inbox")
        return httpx.Response(200, json={"id": "folder-guid"})

    transport = validation.ScopedTransport({}, time.monotonic(), httpx.MockTransport(handler))
    try:
        with httpx.Client(transport=transport) as client:
            client.headers["Prefer"] = 'IdType="ImmutableId"'
            assert validation.resolve_crm_inbox_ids(client) == (
                "06b3fa1c-9e0f-4361-ad73-0c90d9ea82d8", "folder-guid"
            )
        assert len(requests) == 1
        assert all(request.method == "GET" for request in requests)
        assert all(request.url.host == "graph.microsoft.com" for request in requests)
    finally:
        transport.shutdown()


def test_resolve_crm_inbox_ids_rejects_missing_folder_id():
    transport = validation.ScopedTransport({}, time.monotonic(), httpx.MockTransport(
        lambda request: httpx.Response(200, json={"displayName": "Inbox"})
    ))
    try:
        with httpx.Client(transport=transport) as client:
            client.headers["Prefer"] = 'IdType="ImmutableId"'
            with pytest.raises(validation.StopValidation, match="identity response was invalid"):
                validation.resolve_crm_inbox_ids(client)
    finally:
        transport.shutdown()


@pytest.mark.parametrize("continuation", [
    "https://graph.microsoft.com/v1.0/users/other%40avemel.com/mailFolders/inbox/messages?$skip=x",
    "https://graph.microsoft.com.evil.test/v1.0/users/crm%40avemel.com/mailFolders/inbox/messages?$skip=x",
    "https://graph.microsoft.com/v1.0/users/crm%40avemel.com/mailFolders/sentitems/messages?$skip=x",
])
def test_discovery_rejects_continuation_outside_exact_crm_inbox(continuation):
    def handler(request):
        return httpx.Response(200, json={"value": [], "@odata.nextLink": continuation})

    transport = validation.ScopedTransport({}, time.monotonic(), httpx.MockTransport(handler))
    try:
        with httpx.Client(transport=transport) as client:
            client.headers["Prefer"] = 'IdType="ImmutableId"'
            with pytest.raises(validation.StopValidation, match="Metadata continuation rejected:"):
                validation.discover(client, "scope-check", None)
    finally:
        transport.shutdown()


@pytest.mark.parametrize("path", [
    "/v1.0/Users/TRUSTED-MAILBOX-ID/MailFolders('trusted-inbox-id')/Messages",
    "/v1.0/users/TRUSTED%2DMAILBOX%2DID/mailFolders%28%27trusted-inbox-id%27%29/messages",
])
def test_keyed_route_comparison_handles_case_and_percent_encoding(path):
    decoded = [validation.unquote(item, errors="strict") for item in path.split("/")]
    comparison = validation._continuation_scope_comparison(
        decoded, {"trusted-mailbox-id"}, {"trusted-inbox-id"}
    )
    assert comparison == {
        "route_shape_match": True, "mailbox_id_match": True,
        "inbox_id_match": True, "route_match": True,
    }


@pytest.mark.parametrize(("mailbox", "folder", "expected"), [
    ("other-mailbox-id", "trusted-inbox-id", "mailbox_id_mismatch"),
    ("trusted-mailbox-id", "other-folder-id", "inbox_id_mismatch"),
])
def test_keyed_rejection_identifies_which_trusted_id_differs(mailbox, folder, expected):
    path = ["", "v1.0", "users", mailbox, f"mailFolders('{folder}')", "messages"]
    comparison = validation._continuation_scope_comparison(
        path, {"trusted-mailbox-id"}, {"trusted-inbox-id"}
    )
    assert comparison["route_shape_match"] is True
    assert comparison["route_match"] is False
    assert ("mailbox_id_mismatch" if not comparison["mailbox_id_match"]
            else "inbox_id_mismatch") == expected


def test_scope_diagnostic_reports_structure_without_url_identity_or_query_value():
    continuation = ("https://graph.microsoft.com/v1.0/users/private%40other.test/"
                    "mailFolders/sentitems/messages?$skiptoken=secret-value")
    decoded = [validation.unquote(item, errors="strict")
               for item in validation.urlsplit(continuation).path.split("/")]
    comparison = validation._continuation_scope_comparison(decoded, {"crm-id"}, {"inbox-id"})
    try:
        validation._metadata_continuation_failure(
            "path_not_exact_crm_inbox_messages", continuation,
            validation.urlsplit(continuation), comparison,
        )
    except validation.StopValidation as exc:
        diagnostic = str(exc)
    assert "condition=path_not_exact_crm_inbox_messages" in diagnostic
    assert "path_segments=7" in diagnostic
    assert "encoded_segments=1" in diagnostic
    assert "path_shape=root/version/users_collection/opaque_segment/mailFolders_collection/opaque_segment/messages" in diagnostic
    assert "query=present" in diagnostic
    assert "private" not in diagnostic
    assert "other.test" not in diagnostic
    assert "sentitems" not in diagnostic
    assert "secret-value" not in diagnostic
    assert "route_shape_match=True" in diagnostic
    assert "mailbox_id_match=False" in diagnostic
    assert "inbox_id_match=False" in diagnostic
    assert "route_match=False" in diagnostic


def test_scope_diagnostic_classifies_canonical_keyed_path_without_revealing_ids():
    continuation = ("https://graph.microsoft.com/v1.0/users('private-user-id')/"
                    "mailFolders('private-folder-id')/messages?$skiptoken=opaque")
    try:
        validation._metadata_continuation_failure(
            "path_not_exact_crm_inbox_messages", continuation,
            validation.urlsplit(continuation),
        )
    except validation.StopValidation as exc:
        diagnostic = str(exc)
    assert "path_segments=5" in diagnostic
    assert "path_shape=root/version/users_keyed/mailFolders_keyed/messages" in diagnostic
    assert "private-user-id" not in diagnostic
    assert "private-folder-id" not in diagnostic
    assert "opaque" not in diagnostic


def test_sanitized_diagnostic_reports_stage_type_line_and_http_status():
    request = httpx.Request("GET", "https://graph.microsoft.com/sensitive-path")
    response = httpx.Response(503, request=request, text="private response body")
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        validation.set_stage("metadata_discovery")
        diagnostic = validation.sanitized_diagnostic(exc)
    assert "stage=metadata_discovery" in diagnostic
    assert "exception=HTTPStatusError" in diagnostic
    assert "http_status=503" in diagnostic
    assert "line=" in diagnostic
    assert "sensitive-path" not in diagnostic
    assert "private response body" not in diagnostic


def test_transport_guard_reports_category_without_sensitive_request_data():
    transport = validation.ScopedTransport({}, time.monotonic(),
                                          httpx.MockTransport(lambda request: pytest.fail()))
    request = httpx.Request("POST", "https://example.invalid/private-token-path")
    with pytest.raises(validation.TransportGuardError) as error:
        transport.handle_request(request)
    assert error.value.category == "oauth_scope"
    assert transport.rejection_category == "oauth_scope"
    assert "private-token-path" not in str(error.value)
    transport.shutdown()


def test_transport_request_counter_bound_is_distinguished():
    transport = validation.ScopedTransport({}, time.monotonic(),
                                          httpx.MockTransport(lambda request: pytest.fail()))
    transport.requests = validation.REQUEST_LIMIT
    request = httpx.Request("GET", "https://graph.microsoft.com/v1.0/users/crm@avemel.com/"
                            "mailFolders/inbox/messages/delta",
                            headers={"Prefer": 'IdType="ImmutableId"'})
    with pytest.raises(validation.TransportGuardError) as error:
        transport.handle_request(request)
    assert error.value.category == "request_count_limit"
    assert transport.rejection_category == "request_count_limit"
    transport.shutdown()


def test_temporary_config_replaces_placeholder_development_graph_settings(monkeypatch):
    monkeypatch.setenv("GRAPH_CLIENT_SECRET", "synthetic-present-only")
    base = {
        "environment": "development",
        "mail_source": "graph_delta",
        "graph": {
            "tenant_id": "00000000-0000-0000-0000-000000000000",
            "client_id": "00000000-0000-0000-0000-000000000000",
            "client_secret_env": "DEV_UNUSED_GRAPH_SECRET",
            "exclusive_mailboxes": [],
            "extra_mailboxes": [],
            "folders": ["inbox", "sentitems"],
            "domains": ["example.test"],
            "sync_out_of_office": True,
        },
        "ai": {"enabled": True},
    }

    cfg = validation.make_temporary_config(base, ":memory:")

    assert cfg["graph"]["tenant_id"] == "ed2000c2-0af5-4abe-8d29-cd041ed15b0e"
    assert cfg["graph"]["client_id"] == "2b4177e2-287a-4659-a16a-8d1784e822e5"
    assert cfg["mail_source"] == "graph_delta"
    assert cfg["graph"]["exclusive_mailboxes"] == ["crm@avemel.com"]
    assert cfg["graph"]["folders"] == ["inbox"]
    assert cfg["graph"]["client_secret_env"] == "GRAPH_CLIENT_SECRET"
    assert cfg["graph"]["sync_out_of_office"] is False
    assert cfg["ai"]["enabled"] is False
    assert base["graph"]["tenant_id"] == "00000000-0000-0000-0000-000000000000"


def test_delta_filter_preserves_continuation_and_excludes_unrelated_ids():
    allowed = {"target-id": "<target@example.test>"}
    opaque_next = "https://graph.microsoft.com/v1.0/users/crm@avemel.com/mailFolders/inbox/messages/delta?$skiptoken=synthetic"

    def handler(request):
        assert request.method == "GET"
        return httpx.Response(200, json={
            "value": [
                {"id": "unrelated-id", "internetMessageId": "<other@example.test>"},
                {"id": "target-id", "internetMessageId": "<target@example.test>"},
            ],
            "@odata.nextLink": opaque_next,
        })

    transport = validation.ScopedTransport(allowed, time.monotonic(), httpx.MockTransport(handler))
    try:
        with httpx.Client(transport=transport) as client:
            client.headers["Prefer"] = 'IdType="ImmutableId"'
            response = client.get(
                "https://graph.microsoft.com/v1.0/users/crm@avemel.com/mailFolders/inbox/messages/delta"
            )
            body = response.json()
            assert [item["id"] for item in body["value"]] == ["target-id"]
            assert body["@odata.nextLink"] == opaque_next
            with pytest.raises(httpx.RequestError):
                client.get("https://graph.microsoft.com/v1.0/users/crm@avemel.com/messages/unrelated-id/$value")
        assert transport.violation
    finally:
        transport.shutdown()


def test_delta_filter_preserves_allowlisted_tombstone_without_message_id():
    allowed = {"verified-synthetic-id": "<verified@example.test>"}
    delta_url = ("https://graph.microsoft.com/v1.0/users/crm@avemel.com/"
                 "mailFolders/inbox/messages/delta")
    delta_link = delta_url + "?$deltatoken=offline"

    def handler(request):
        return httpx.Response(200, json={"value": [
            {"id": "unrelated-id", "@removed": {"reason": "deleted"}},
            {"id": "verified-synthetic-id", "@removed": {"reason": "deleted"}},
        ], "@odata.deltaLink": delta_link})

    transport = validation.ScopedTransport(allowed, time.monotonic(), httpx.MockTransport(handler))
    try:
        with httpx.Client(transport=transport) as client:
            client.headers["Prefer"] = 'IdType="ImmutableId"'
            response = client.get(delta_url)
        assert response.json()["value"] == [
            {"id": "verified-synthetic-id", "@removed": {"reason": "deleted"}}
        ]
        assert response.json()["@odata.deltaLink"] == delta_link
        assert transport.violation is False
        assert transport.delta_200 == 1
    finally:
        transport.shutdown()


def test_delta_filter_still_rejects_allowlisted_non_tombstone_message_id_mismatch():
    allowed = {"verified-synthetic-id": "<expected@example.test>"}
    transport = validation.ScopedTransport({}, time.monotonic(), httpx.MockTransport(
        lambda request: httpx.Response(200, json={"value": [
            {"id": "verified-synthetic-id", "internetMessageId": "<other@example.test>"}
        ], "@odata.deltaLink": (
            "https://graph.microsoft.com/v1.0/users/crm@avemel.com/"
            "mailFolders/inbox/messages/delta?$deltatoken=offline"
        )})
    ))
    transport.allowed = allowed
    request = httpx.Request(
        "GET", "https://graph.microsoft.com/v1.0/users/crm@avemel.com/"
        "mailFolders/inbox/messages/delta",
        headers={"Prefer": 'IdType="ImmutableId"'},
    )
    try:
        with pytest.raises(httpx.RequestError):
            transport.handle_request(request)
        assert transport.violation
        assert transport.rejection_category == "allowlisted_message_id_mismatch"
    finally:
        transport.shutdown()


def test_delta_tombstone_advances_cursor_and_replay_deduplicates(graph_env):
    cfg, conn, pipeline = graph_env
    graph_id = "verified-synthetic-id"
    delta_urls = [
        ("https://graph.microsoft.com/v1.0/users/crm@avemel.com/mailFolders/inbox/"
         "messages/delta?$deltatoken=first"),
        ("https://graph.microsoft.com/v1.0/users/crm@avemel.com/mailFolders/inbox/"
         "messages/delta?$deltatoken=second"),
    ]
    calls = []

    def handler(request):
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "offline-only"})
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(200, json={
                "value": [
                    {"id": "unrelated-id", "@removed": {"reason": "deleted"}},
                    {"id": graph_id, "@removed": {"reason": "deleted"}},
                ],
                "@odata.deltaLink": delta_urls[0],
            })
        return httpx.Response(200, json={"value": [
            {"id": graph_id, "@removed": {"reason": "deleted"}},
        ], "@odata.deltaLink": delta_urls[1]})

    transport = validation.ScopedTransport(
        {graph_id: "<verified@example.test>"}, time.monotonic(), httpx.MockTransport(handler)
    )
    try:
        source = GraphMailboxesSource(cfg["graph"], conn, ["crm@avemel.com"],
                                      transport=transport, exclusive=True)
        for page in source.fetch_delta_pages():
            pipeline.store_graph_delta_page(page)
        state = validation.load_tenant_cursor_state(
            conn, cfg["graph"]["tenant_id"], "crm@avemel.com", "inbox"
        )
        assert state.state_kind.value == "DELTA" and state.revision == 1
        assert state.cursor_url == delta_urls[0]
        row = conn.execute(
            "SELECT graph_item_id,status FROM source_messages"
        ).fetchall()
        assert [tuple(item) for item in row] == [(graph_id, "TOMBSTONED")]

        for page in source.fetch_delta_pages():
            pipeline.store_graph_delta_page(page)
        replayed = conn.execute(
            "SELECT graph_item_id,status FROM source_messages"
        ).fetchall()
        assert [tuple(item) for item in replayed] == [(graph_id, "TOMBSTONED")]
        state = validation.load_tenant_cursor_state(
            conn, cfg["graph"]["tenant_id"], "crm@avemel.com", "inbox"
        )
        assert state.revision == 2 and state.cursor_url == delta_urls[1]
        assert not transport.violation
        assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    finally:
        transport.shutdown()


def test_graph_write_methods_are_rejected_before_transport():
    transport = validation.ScopedTransport({}, time.monotonic(), httpx.MockTransport(
        lambda request: pytest.fail("write request reached transport")
    ))
    try:
        with httpx.Client(transport=transport) as client:
            client.headers["Prefer"] = 'IdType="ImmutableId"'
            with pytest.raises(httpx.RequestError):
                client.post("https://graph.microsoft.com/v1.0/users/crm@avemel.com/sendMail")
        assert transport.violation
    finally:
        transport.shutdown()


def test_mocked_actual_delta_source_and_atomic_storage_are_allowlisted(graph_env):
    cfg, conn, pipeline = graph_env
    tenant = cfg["graph"]["tenant_id"]
    message_id = "<synthetic-delta-source@example.test>"
    raw = make("sender@example.test", "crm@avemel.com", "Synthetic CRM validation",
               "Synthetic non-actionable validation content.",
               headers={"Message-ID": message_id})
    allowed = {"synthetic-graph-id": message_id}
    delta_link = ("https://graph.microsoft.com/v1.0/users/crm@avemel.com/"
                  "mailFolders/inbox/messages/delta?$deltatoken=offline")
    mime_requests = []

    def handler(request):
        if request.url.host == "login.microsoftonline.com":
            assert request.method == "POST"
            return httpx.Response(200, json={"access_token": "offline-only"})
        assert request.method == "GET"
        assert request.url.host == "graph.microsoft.com"
        assert request.headers.get("Prefer") == 'IdType="ImmutableId"'
        if request.url.path.endswith("/$value"):
            mime_requests.append(request.url.path)
            return httpx.Response(200, content=raw)
        return httpx.Response(200, json={
            "value": [
                {"id": "unrelated-id", "internetMessageId": "<other@example.test>",
                 "receivedDateTime": "2099-01-01T00:00:00Z"},
                {"id": "synthetic-graph-id", "internetMessageId": message_id,
                 "receivedDateTime": "2099-01-01T00:00:01Z"},
            ],
            "@odata.deltaLink": delta_link,
        })

    transport = validation.ScopedTransport(allowed, time.monotonic(), httpx.MockTransport(handler))
    try:
        source = GraphMailboxesSource(cfg["graph"], conn, ["crm@avemel.com"],
                                      transport=transport, exclusive=True)
        for page in source.fetch_delta_pages():
            pipeline.store_graph_delta_page(page)
        assert transport.delta_200 == 1
        assert transport.mime_ids == ["synthetic-graph-id"]
        assert len(mime_requests) == 1
        assert conn.execute("SELECT COUNT(*) FROM source_messages").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        state = conn.execute(
            "SELECT state_kind,revision FROM graph_delta_cursors WHERE tenant_id=?", (tenant,)
        ).fetchone()
        assert tuple(state) == ("DELTA", 1)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        transport.shutdown()


def test_existing_parser_storage_and_duplicate_path_create_no_tasks(tmp_path):
    conn = db.connect(str(tmp_path / "validation.sqlite"))
    cfg = {
        "environment": "development",
        "scheduling": {"workdays": [0, 1, 2, 3, 4], "holidays": [],
                       "workday_hours": 7, "default_turnaround_days": {"normal": 5}},
        "routing": {"mode": "direct"},
    }
    try:
        pipeline = Pipeline(conn, cfg, Directory([]), classifier=None)
        message = EmailMessage()
        message["From"] = "synthetic.sender@example.test"
        message["To"] = "crm.recipient@avemel.com"
        message["Cc"] = "copy.recipient@example.test"
        message["Message-ID"] = "<synthetic-validation@example.test>"
        message["Subject"] = "Avemel validation synthetic"
        message.set_content("Synthetic non-actionable validation message.")
        raw = message.as_bytes()
        email_id = pipeline.store_raw(raw)
        assert pipeline.store_raw(raw) == email_id
        row = conn.execute("SELECT * FROM emails WHERE id=?", (email_id,)).fetchone()
        validation.check_stored_headers(validation.parse_message(raw), row)
        assert row["sender"] == "synthetic.sender@example.test"
        assert json.loads(row["to_json"]) == ["crm.recipient@avemel.com"]
        assert json.loads(row["cc_json"]) == ["copy.recipient@example.test"]
        assert conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        conn.close()
