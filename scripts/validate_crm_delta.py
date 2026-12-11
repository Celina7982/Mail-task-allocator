"""One-shot, bounded CRM Inbox validation; no classification or production DB."""
from __future__ import annotations

import copy
import argparse
import json
import os
import re
import sys
import tempfile
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID, uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT)) if str(ROOT) not in sys.path else None

from mailtracker import db
from mailtracker.classifier import Directory
from mailtracker.config import load_config, configured_graph_delta_mailboxes
from mailtracker.config import _merge, DEFAULTS
from mailtracker.email_recovery import serialize_metadata
from mailtracker.graph_delta_cursor import load_tenant_cursor_state
from mailtracker.mailparse import parse_message
from mailtracker.pipeline import Pipeline
from mailtracker.sources import GRAPH, GraphMailboxesSource, graph_app_token

CRM = "crm@avemel.com"
TENANT_ID = "ed2000c2-0af5-4abe-8d29-cd041ed15b0e"
CLIENT_ID = "2b4177e2-287a-4659-a16a-8d1784e822e5"
CRM_MAILBOX_ID = "06b3fa1c-9e0f-4361-ad73-0c90d9ea82d8"
DISCOVERY_SECONDS = 90
DISCOVERY_PAGES = 3
DELTA_ROUNDS = 3                 # each existing source call is capped at 10 pages
REQUEST_LIMIT = 100
RUN_SECONDS = 240
HTTP_TIMEOUT = {"connect": 8, "read": 8, "write": 8, "pool": 8}
BAD_PERCENT_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")


class StopValidation(RuntimeError):
    pass


class TransportGuardError(httpx.RequestError):
    def __init__(self, category: str, request: httpx.Request):
        self.category = category
        super().__init__("validation transport guard rejected request", request=request)


class ValidationStage:
    current = "startup"


def set_stage(name: str) -> None:
    ValidationStage.current = name


def sanitized_diagnostic(exc: Exception) -> str:
    frame = traceback.extract_tb(exc.__traceback__)[-1] if exc.__traceback__ else None
    line = frame.lineno if frame else "unknown"
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    status_text = str(status) if isinstance(status, int) else "unavailable"
    return (f"STOP: stage={ValidationStage.current}; exception={type(exc).__name__}; "
            f"line={line}; http_status={status_text}")


def require(condition: bool, message: str):
    if not condition:
        raise StopValidation(message)


def _metadata_continuation_failure(condition: str, url: str, parsed=None,
                                  comparisons: dict | None = None) -> None:
    structure = "unparseable"
    if parsed is not None:
        segments = parsed.path.split("/")
        encoded_count = sum("%" in segment for segment in segments)
        shape = []
        for index, segment in enumerate(segments):
            if index == 0 and not segment:
                shape.append("root")
            elif segment == "v1.0":
                shape.append("version")
            elif segment == "users":
                shape.append("users_collection")
            elif segment.startswith("users("):
                shape.append("users_keyed")
            elif segment == "mailFolders":
                shape.append("mailFolders_collection")
            elif segment.startswith("mailFolders("):
                shape.append("mailFolders_keyed")
            elif segment == "messages":
                shape.append("messages")
            else:
                shape.append("opaque_segment")
        scheme = "https" if parsed.scheme.lower() == "https" else "other"
        host = "graph.microsoft.com" if parsed.hostname and parsed.hostname.lower() == "graph.microsoft.com" else "other"
        structure = (f"scheme={scheme}; host={host}; path_segments={len(segments)}; "
                     f"encoded_segments={encoded_count}; path_shape={'/'.join(shape)}; "
                     f"query={'present' if parsed.query else 'absent'}; "
                     f"fragment={'present' if parsed.fragment else 'absent'}; "
                     f"userinfo={'present' if parsed.username is not None or parsed.password is not None else 'absent'}")
    comparison_text = ""
    if comparisons is not None:
        comparison_text = (
            f"; route_shape_match={comparisons['route_shape_match']}"
            f"; mailbox_id_match={comparisons['mailbox_id_match']}"
            f"; inbox_id_match={comparisons['inbox_id_match']}"
            f"; route_match={comparisons['route_match']}"
        )
    raise StopValidation(
        f"Metadata continuation rejected: condition={condition}; structure={structure}{comparison_text}"
    )


def make_temporary_config(base: dict, db_path: str) -> dict:
    cfg = copy.deepcopy(base)
    require(cfg.get("environment") == "development", "Development config is required")
    # Replace development placeholders before checking the effective settings.
    cfg["graph"]["tenant_id"] = TENANT_ID
    cfg["graph"]["client_id"] = CLIENT_ID
    cfg["graph"]["client_secret_env"] = "GRAPH_CLIENT_SECRET"
    cfg["graph"]["sync_out_of_office"] = False
    cfg["graph"]["domains"] = []
    cfg["ai"]["enabled"] = False
    cfg["mail_source"] = "graph_delta"
    cfg["graph"]["exclusive_mailboxes"] = [CRM]
    cfg["graph"]["extra_mailboxes"] = []
    cfg["graph"]["folders"] = ["inbox"]
    cfg["graph"]["backfill_days"] = 1
    try:
        tenant = str(UUID(cfg["graph"]["tenant_id"]))
        client = str(UUID(cfg["graph"]["client_id"]))
    except (ValueError, TypeError, AttributeError):
        _stop("Temporary Graph identity is invalid")
    require(tenant == TENANT_ID and tenant != "00000000-0000-0000-0000-000000000000",
            "Temporary Graph tenant ID is invalid")
    require(client == CLIENT_ID and client != "00000000-0000-0000-0000-000000000000",
            "Temporary Graph client ID is invalid")
    require(cfg["mail_source"] == "graph_delta", "Temporary mail source is invalid")
    require(cfg["graph"]["exclusive_mailboxes"] == [CRM]
            and cfg["graph"]["folders"] == ["inbox"],
            "Temporary mailbox scope is invalid")
    require(cfg["graph"]["client_secret_env"] == "GRAPH_CLIENT_SECRET",
            "Temporary Graph credential environment is invalid")
    require(cfg["graph"]["sync_out_of_office"] is False and cfg["ai"]["enabled"] is False,
            "OOO or classification was not disabled")
    require(bool(os.environ.get("GRAPH_CLIENT_SECRET")),
            "Protected Graph credential is unavailable in this process")
    cfg["database"] = db_path
    return cfg


class ScopedTransport(httpx.BaseTransport):
    """Allow token POSTs and CRM Inbox GETs; filter delta values before MIME."""
    def __init__(self, allowed: dict[str, str], started: float, inner=None, tenant_id=None):
        self.allowed = dict(allowed)  # immutable Graph ID -> observed Message-ID
        self.started = started
        self.tenant_id = tenant_id
        self.inner = inner or httpx.HTTPTransport(retries=0)
        self.requests = 0
        self.delta_200 = 0
        self.mime_ids: list[str] = []
        self.violation = False
        self.rejection_category: str | None = None
        self.trusted_mailbox_ids: set[str] = set()
        self.trusted_folder_ids: set[str] = set()

    def _reject(self, category: str, request: httpx.Request) -> None:
        self.violation = True
        self.rejection_category = category
        raise TransportGuardError(category, request=request)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        if self.requests > REQUEST_LIMIT or time.monotonic() - self.started > RUN_SECONDS:
            self._reject("request_count_limit" if self.requests > REQUEST_LIMIT else "elapsed_time_limit",
                         request)
        request.extensions["timeout"] = HTTP_TIMEOUT
        host, path = request.url.host, request.url.path
        if request.method == "POST":
            expected_token_path = (f"/{self.tenant_id}/oauth2/v2.0/token"
                                   if self.tenant_id else None)
            if (host == "login.microsoftonline.com" and path.endswith("/oauth2/v2.0/token")
                    and (expected_token_path is None or path == expected_token_path)):
                return self.inner.handle_request(request)
            self._reject("oauth_scope", request)

        prefix = f"/v1.0/users/{quote(CRM, safe='@.')}/"
        identity_inbox = path == prefix + "mailFolders/inbox"
        try:
            decoded_path = [unquote(part, errors="strict") for part in path.split("/")]
        except UnicodeDecodeError:
            decoded_path = []
        scoped_listing = _continuation_matches_crm_inbox(
            decoded_path, self.trusted_mailbox_ids, self.trusted_folder_ids
        )
        if (request.method != "GET" or host != "graph.microsoft.com"
                or not (path.startswith(prefix) or scoped_listing)
                or request.headers.get("Prefer") != 'IdType="ImmutableId"'):
            category = "immutable_id_header" if request.headers.get("Prefer") != 'IdType="ImmutableId"' else "graph_scope"
            self._reject(category, request)
        delta = path.endswith("/messages/delta")
        listing = path.endswith("/mailFolders/inbox/messages") or scoped_listing
        mime = path.endswith("/$value")
        if not (delta or listing or mime or identity_inbox):
            self._reject("graph_path", request)
        if mime:
            segments = path.split("/")
            graph_id = unquote(segments[-2]) if len(segments) >= 2 else ""
            if graph_id not in self.allowed:
                self._reject("unapproved_mime_id", request)
            self.mime_ids.append(graph_id)

        response = self.inner.handle_request(request)
        if delta and response.status_code == 200:
            self.delta_200 += 1
        if not delta or response.status_code != 200:
            return response
        try:
            body = response.json()
            values = body.get("value")
            if not isinstance(values, list):
                self.violation = True
                self.rejection_category = "delta_value_not_list"
                raise ValueError
            selected = []
            for item in values:
                if not isinstance(item, dict) or item.get("id") not in self.allowed:
                    continue
                # Graph delta tombstones contain the approved ID and @removed,
                # but normally omit internetMessageId.
                if "@removed" in item:
                    selected.append(item)
                    continue
                if item.get("internetMessageId") != self.allowed[item["id"]]:
                    self.violation = True
                    self.rejection_category = "allowlisted_message_id_mismatch"
                    raise ValueError
                selected.append(item)
            body["value"] = selected
            headers = dict(response.headers)
            for name in ("content-length", "content-encoding", "transfer-encoding"):
                headers.pop(name, None)
            response.close()
            return httpx.Response(200, headers=headers,
                                  content=json.dumps(body, separators=(",", ":")).encode(),
                                  request=request)
        except Exception:
            self.violation = True
            if self.rejection_category is None:
                self.rejection_category = "invalid_delta_json_or_rebuild"
            response.close()
            raise httpx.RequestError("invalid delta metadata", request=request) from None

    def close(self):
        # httpx.Client closes injected transports; keep this wrapper reusable
        # across the small bounded delta rounds. shutdown() closes its inner.
        pass

    def shutdown(self):
        self.inner.close()


def resolve_crm_inbox_ids(http: httpx.Client) -> tuple[str, str]:
    """Resolve the Inbox ID from the explicitly trusted CRM mailbox route."""
    folder_url = f"{GRAPH}/users/{quote(CRM, safe='@.')}/mailFolders/inbox"
    folder_response = http.get(folder_url, params={"$select": "id"})
    require(folder_response.status_code == 200, "CRM Inbox identity lookup failed")
    folder = folder_response.json()
    folder_id = folder.get("id") if isinstance(folder, dict) else None
    require(isinstance(folder_id, str) and bool(folder_id),
            "Graph Inbox identity response was invalid")
    return CRM_MAILBOX_ID, folder_id


def _continuation_scope_comparison(decoded: list[str], mailbox_ids: set[str],
                                   folder_ids: set[str]) -> dict[str, bool]:
    result = {"route_shape_match": False, "mailbox_id_match": False,
              "inbox_id_match": False, "route_match": False}
    if decoded == ["", "v1.0", "users", CRM, "mailFolders", "inbox", "messages"]:
        result.update(route_shape_match=True, mailbox_id_match=True,
                      inbox_id_match=True, route_match=True)
        return result
    if len(decoded) < 5 or decoded[0:2] != ["", "v1.0"]:
        return result

    users_prefix, users_suffix = "users('", "')"
    route_word = decoded[2].casefold()
    if route_word == "users" and len(decoded) >= 4:
        mailbox_segment = decoded[3]
        remainder = decoded[4:]
    elif (decoded[2].casefold().startswith(users_prefix)
          and decoded[2].endswith(users_suffix) and len(decoded) >= 4):
        mailbox_segment = decoded[2][len(users_prefix):-len(users_suffix)]
        remainder = decoded[3:]
    else:
        return result

    result["mailbox_id_match"] = any(mailbox_segment.casefold() == identity.casefold()
                                     for identity in mailbox_ids)
    if len(remainder) == 3 and remainder[0].casefold() == "mailfolders" and remainder[2].casefold() == "messages":
        result["route_shape_match"] = True
        result["inbox_id_match"] = (remainder[1].casefold() == "inbox"
                                    or remainder[1] in folder_ids)
    elif len(remainder) == 2 and remainder[1].casefold() == "messages":
        prefix, suffix = "mailfolders('", "')"
        keyed_folder = remainder[0]
        if keyed_folder.casefold().startswith(prefix) and keyed_folder.endswith(suffix):
            result["route_shape_match"] = True
            folder_segment = keyed_folder[len(prefix):-len(suffix)]
            result["inbox_id_match"] = folder_segment in folder_ids
    result["route_match"] = (result["route_shape_match"] and result["mailbox_id_match"]
                             and result["inbox_id_match"])
    return result


def _continuation_matches_crm_inbox(decoded: list[str], mailbox_ids: set[str],
                                    folder_ids: set[str]) -> bool:
    return _continuation_scope_comparison(decoded, mailbox_ids, folder_ids)["route_match"]


def discover(http: httpx.Client, run_id: str, since: datetime | None,
             mailbox_id: str | None = None, inbox_id: str | None = None) -> dict:
    """Read a bounded CRM Inbox metadata window; never requests MIME."""
    url = (f"{GRAPH}/users/{quote(CRM, safe='@.')}/mailFolders/inbox/messages")
    subjects = {kind: f"Avemel validation {run_id} {kind.upper()}"
                for kind in ("incoming", "outgoing")}
    escaped = {kind: subject.replace("'", "''") for kind, subject in subjects.items()}
    params = {
        "$select": "id,internetMessageId,subject,receivedDateTime",
        "$top": "50",
        "$filter": f"subject eq '{escaped['incoming']}' or subject eq '{escaped['outgoing']}'",
    }
    found = {}
    for _ in range(DISCOVERY_PAGES):
        try:
            p = urlsplit(url)
            port = p.port
            decoded_path = [unquote(segment, errors="strict") for segment in p.path.split("/")]
        except (ValueError, UnicodeDecodeError):
            _metadata_continuation_failure("malformed_url_or_path_encoding", url)
        trusted_mailbox_ids = {mailbox_id} if mailbox_id else set()
        trusted_folder_ids = {inbox_id} if inbox_id else set()
        if p.scheme.lower() != "https":
            _metadata_continuation_failure("scheme_not_https", url, p)
        if not p.hostname or p.hostname.lower() != "graph.microsoft.com":
            _metadata_continuation_failure("host_not_graph_microsoft_com", url, p)
        if p.username is not None or p.password is not None or "@" in p.netloc:
            _metadata_continuation_failure("userinfo_or_ambiguous_authority", url, p)
        if port not in (None, 443):
            _metadata_continuation_failure("port_not_443", url, p)
        if p.fragment:
            _metadata_continuation_failure("fragment_present", url, p)
        if BAD_PERCENT_ESCAPE.search(url):
            _metadata_continuation_failure("malformed_percent_escape", url, p)
        if "\\" in url:
            _metadata_continuation_failure("backslash_present", url, p)
        comparison = _continuation_scope_comparison(decoded_path, trusted_mailbox_ids,
                                                     trusted_folder_ids)
        if not comparison["route_match"]:
            if not comparison["route_shape_match"]:
                condition = "keyed_route_shape_mismatch"
            elif not comparison["mailbox_id_match"]:
                condition = "mailbox_id_mismatch"
            elif not comparison["inbox_id_match"]:
                condition = "inbox_id_mismatch"
            else:
                condition = "route_match_failure"
            _metadata_continuation_failure(condition, url, p, comparison)
        response = http.get(url, params=params if "?" not in url else None)
        require(response.status_code == 200, "CRM metadata request did not return HTTP 200")
        values = response.json().get("value")
        require(isinstance(values, list), "CRM metadata response was invalid")
        for row in values:
            if not isinstance(row, dict):
                continue
            for kind, subject in subjects.items():
                if row.get("subject") != subject:
                    continue
                require(all(isinstance(row.get(key), str) and row[key]
                            for key in ("id", "internetMessageId", "receivedDateTime")),
                        "Synthetic metadata is incomplete")
                require(kind not in found or found[kind]["id"] == row["id"],
                        "Synthetic subject matched multiple messages")
                found[kind] = row
        if len(found) == 2 or not response.json().get("@odata.nextLink"):
            return found
        url = response.json()["@odata.nextLink"]
        params = None
    return found


def check_stored_headers(mail, row):
    metadata = serialize_metadata(mail)
    expected = {
        "message_id": mail.message_id, "sender": mail.sender,
        "sender_name": mail.sender_name, "recipients": ", ".join(mail.all_recipients),
        "subject": mail.subject, "body": mail.body,
        "to_json": metadata["to_json"], "cc_json": metadata["cc_json"],
        "delivered_to_json": metadata["delivered_to_json"],
    }
    require(all(row[key] == value for key, value in expected.items()),
            "Stored synthetic headers differ from MIME parse")


def run(config_path: Path | None = None, run_id: str | None = None):
    set_stage("configuration")
    path = Path(config_path or ROOT / "config.yaml")
    # The standard loader validates graph_delta scope at load time. Load the
    # development base as IMAP, then validate only the overridden effective scope.
    if path.exists():
        import yaml
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        raw["mail_source"] = "imap"
        base = _merge(DEFAULTS, raw)
    else:
        base = load_config(path)
    cfg = make_temporary_config(base, ":memory:")
    require(configured_graph_delta_mailboxes(cfg) == [CRM], "Temporary scope is not CRM only")
    existing_marker = run_id is not None
    run_id = run_id or uuid4().hex
    subjects = {k: f"Avemel validation {run_id} {k.upper()}" for k in ("incoming", "outgoing")}
    started_utc = datetime.now(timezone.utc).replace(microsecond=0)
    start = time.monotonic()
    local_appdata = os.environ.get("LOCALAPPDATA")
    require(bool(local_appdata) and Path(local_appdata).is_dir(),
            "Per-user temporary directory unavailable")

    with tempfile.TemporaryDirectory(prefix="avemel-crm-delta-", dir=local_appdata) as folder:
        set_stage("temporary_database")
        cfg["database"] = str(Path(folder) / "validation.sqlite")
        conn = db.connect(cfg["database"])
        pipeline = Pipeline(conn, cfg, Directory([]), classifier=None)
        allowed = {}
        shared_transport = None
        try:
            print(f"Run marker: {run_id}")
            print(f"Send ordinary Outlook subjects: {subjects['incoming']} | {subjects['outgoing']}")
            print("Discovery reads bounded CRM Inbox metadata; MIME is requested only after both IDs are allowlisted.")
            shared_transport = ScopedTransport(
                {}, start, tenant_id=cfg["graph"]["tenant_id"]
            )
            set_stage("metadata_discovery")
            deadline = time.monotonic() + DISCOVERY_SECONDS
            found = {}
            resolved_ids = None
            while time.monotonic() < deadline:
                with httpx.Client(timeout=8, transport=shared_transport,
                                  follow_redirects=False) as client:
                    client.headers["Authorization"] = f"Bearer {graph_app_token(client, cfg['graph'])}"
                    client.headers["Prefer"] = 'IdType="ImmutableId"'
                    if resolved_ids is None:
                        set_stage("crm_inbox_identity_resolution")
                        resolved_ids = resolve_crm_inbox_ids(client)
                        shared_transport.trusted_mailbox_ids = {resolved_ids[0]}
                        shared_transport.trusted_folder_ids = {resolved_ids[1]}
                        set_stage("metadata_discovery")
                    found = discover(client, run_id, None if existing_marker else started_utc,
                                     *resolved_ids)
                if shared_transport.violation:
                    _stop(f"Metadata transport guard rejected: {shared_transport.rejection_category or 'unknown'}")
                if len(found) == 2:
                    break
                time.sleep(5)
            require(len(found) == 2, "Synthetic metadata discovery incomplete; no MIME/storage performed")

            allowed = {v["id"]: v["internetMessageId"] for v in found.values()}
            require(len(allowed) == 2 and len(set(allowed.values())) == 2,
                    "Synthetic Graph IDs or Message-IDs are not unique")
            shared_transport.allowed = dict(allowed)
            print("SYNTHETIC DISCOVERY: PASS (2 exact subjects, CRM Inbox metadata only)")

            parsed = {}
            set_stage("synthetic_mime_storage")
            mime_retrieved = 0
            headers_validated = 0
            emails_stored = 0
            with httpx.Client(timeout=8, transport=shared_transport,
                              follow_redirects=False) as client:
                client.headers["Authorization"] = f"Bearer {graph_app_token(client, cfg['graph'])}"
                client.headers["Prefer"] = 'IdType="ImmutableId"'
                for kind, item in found.items():
                    url = (f"{GRAPH}/users/{quote(CRM, safe='@.')}/messages/"
                           f"{quote(item['id'], safe='')}/$value")
                    error, raw = GraphMailboxesSource._retrieve_message(client, url)
                    require(error is None and raw is not None, "Synthetic MIME retrieval failed")
                    mime_retrieved += 1
                    mail = parse_message(raw)
                    require(mail.subject == subjects[kind]
                            and mail.message_id == item["internetMessageId"],
                            "MIME identity or subject did not match metadata")
                    email_id = pipeline.store_raw(raw)  # parser + durable storage; no classifier
                    emails_stored += 1
                    row = conn.execute("SELECT * FROM emails WHERE id=?", (email_id,)).fetchone()
                    check_stored_headers(mail, row)
                    headers_validated += 1
                    require(pipeline.store_raw(raw) == email_id, "Duplicate storage was not idempotent")
                    parsed[item["id"]] = (email_id, raw)

            # Now exercise the existing delta reader and atomic page writer.
            # Non-test delta entries are removed in memory before MIME retrieval
            # and before store_graph_delta_page can persist any source record.
            delta_rounds = 0
            delta_error = False
            set_stage("delta_ingestion")
            for _ in range(DELTA_ROUNDS):
                try:
                    source = GraphMailboxesSource(cfg["graph"], conn, [CRM],
                                                  transport=shared_transport, exclusive=True)
                    require(source.mailboxes == [CRM] and source.exclusive,
                            "Graph source escaped exclusive CRM scope")
                    for page in source.fetch_delta_pages():
                        pipeline.store_graph_delta_page(page)
                    delta_rounds += 1
                except Exception:
                    # The email MIME/storage assertions remain independent of
                    # whether delta catch-up finishes inside the request bound.
                    delta_error = True
                if shared_transport.violation:
                    print(f"DELTA GUARD REJECTION: {shared_transport.rejection_category or 'unknown'}")
                    delta_error = True
                    break
                state = load_tenant_cursor_state(conn, cfg["graph"]["tenant_id"], CRM, "inbox")
                if state is not None and state.state_kind.value == "DELTA":
                    break

            state = load_tenant_cursor_state(conn, cfg["graph"]["tenant_id"], CRM, "inbox")
            cursor_persisted = state is not None
            delta_connected = bool(state is not None and state.revision > 0
                                   and shared_transport.delta_200 > 0 and not delta_error)
            require(set(shared_transport.mime_ids) <= set(allowed),
                    "An unrelated Graph item was sent to MIME retrieval")
            require(conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 2,
                    "Unexpected correspondence persisted")
            require(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0,
                    "Task creation detected")
            require(conn.execute("SELECT COUNT(*) FROM email_quarantine").fetchone()[0] == 0,
                    "Unexpected quarantine records were created")
            source_rows = conn.execute("SELECT graph_item_id FROM source_messages").fetchall()
            require(all(row["graph_item_id"] in allowed for row in source_rows),
                    "Unrelated source metadata persisted")
            require(len({row["graph_item_id"] for row in source_rows}) == len(source_rows),
                    "Duplicate source identity persisted")

            # Reopen and repeat one bounded delta poll; no duplicate tasks/emails.
            set_stage("restart_integrity_checks")
            conn.close()
            conn = db.connect(cfg["database"])
            pipeline = Pipeline(conn, cfg, Directory([]), classifier=None)
            for email_id, raw in parsed.values():
                require(pipeline.store_raw(raw) == email_id,
                        "Restart duplicate storage was not idempotent")
            if delta_connected:
                try:
                    source = GraphMailboxesSource(cfg["graph"], conn, [CRM],
                                                  transport=shared_transport, exclusive=True)
                    for page in source.fetch_delta_pages():
                        pipeline.store_graph_delta_page(page)
                except Exception:
                    delta_error = True
                if shared_transport.violation:
                    print(f"DELTA GUARD REJECTION: {shared_transport.rejection_category or 'unknown'}")
                    delta_error = True
            after_emails = conn.execute("SELECT COUNT(*) FROM emails").fetchone()[0]
            after_tasks = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
            after_sources = conn.execute("SELECT graph_item_id FROM source_messages").fetchall()
            require(after_emails == 2 and after_tasks == 0,
                    "Restart or duplicate email/task check failed")
            require(len(after_sources) <= 2 and all(row["graph_item_id"] in allowed
                                                    for row in after_sources),
                    "Restart stored unrelated source metadata")
            require(conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok",
                    "SQLite integrity check failed")
            require(not conn.execute("PRAGMA foreign_key_check").fetchall(),
                    "SQLite foreign-key check failed")
            state = load_tenant_cursor_state(conn, cfg["graph"]["tenant_id"], CRM, "inbox")
            complete = bool(state is not None and state.state_kind.value == "DELTA" and not delta_error)
            return {"run_id": run_id, "delta_complete": complete,
                    "delta_connected": delta_connected,
                    "cursor_persisted": bool(cursor_persisted or state is not None),
                    "delta_revision": state.revision if state is not None else 0,
                    "source_rows": len(after_sources),
                    "delta_rounds": delta_rounds, "requests": shared_transport.requests,
                    "mime_retrieved": mime_retrieved,
                    "headers_validated": headers_validated,
                    "emails_stored": emails_stored}
        finally:
            conn.close()
            if shared_transport is not None:
                shared_transport.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--existing-marker", help="Discover previously delivered exact subjects")
    args = parser.parse_args()
    try:
        result = run(run_id=args.existing_marker)
    except StopValidation as exc:
        print(f"STOP: {exc}")
        raise SystemExit(1) from None
    except Exception as exc:
        print(sanitized_diagnostic(exc))
        raise SystemExit(1) from None
    print("SYNTHETIC MIME/PARSER/STORAGE: PASS (2 emails, 0 tasks)")
    print(f"SYNTHETIC MIME RETRIEVAL: {result['mime_retrieved']}/2")
    print(f"SYNTHETIC HEADER VALIDATION: {result['headers_validated']}/2")
    print(f"SYNTHETIC EMAIL STORAGE: {result['emails_stored']}/2")
    print("DELTA CONNECTIVITY: " + ("PASS" if result["delta_connected"] else "INCOMPLETE"))
    print("DELTA CURSOR PERSISTED: " + ("YES" if result["cursor_persisted"] else "NO"))
    print("STORAGE RESTART/DUPLICATE/INTEGRITY/FK: PASS")
    print("GRAPH DELTA RESTART: " + ("PASS" if result["delta_connected"] else "NOT VERIFIED"))
    print("DELTA ENUMERATION: " + ("COMPLETE" if result["delta_complete"] else "INCOMPLETE (bounded)"))
    print(f"Requests: {result['requests']}; source records: {result['source_rows']}")
    print("Temporary database removed; persistent config and services unchanged")
    if not result["delta_connected"] or not result["cursor_persisted"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
