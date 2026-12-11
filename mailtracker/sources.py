"""Mailbox connectors.

- ImapSource:           one catch-all mailbox over IMAP (Gmail, cPanel, most hosts).
- GraphSource:          one catch-all mailbox in Microsoft 365.
- GraphMailboxesSource: legacy staff discovery and explicit exclusive Graph delta scopes.
"""
from __future__ import annotations

import imaplib
import logging
import math
import os
import threading
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Callable, Iterator
from urllib.parse import quote, urlencode
from uuid import UUID

import httpx
from .observability import event

log = logging.getLogger(__name__)

# Each source yields (raw_bytes, ack) - call ack() once the message is safely stored.
Item = tuple[bytes, Callable[[], None]]


def _secret(env_name: str) -> str:
    value = os.environ.get(env_name, "")
    if not value:
        raise RuntimeError(f"environment variable {env_name} is not set")
    return value


class ImapSource:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.stop_event = None

    def fetch(self) -> Iterator[Item]:
        c = self.cfg
        conn = imaplib.IMAP4_SSL(c["host"], int(c.get("port", 993)), timeout=60)
        try:
            conn.login(c["username"], _secret(c["password_env"]))
            conn.select(c.get("folder", "INBOX"))
            typ, data = conn.uid("search", None, "UNSEEN")
            uids = data[0].split() if typ == "OK" and data and data[0] else []
            log.info("IMAP: %d unread message(s)", len(uids))
            for uid in uids:
                if self.stop_event is not None and self.stop_event.is_set():
                    return
                typ, msg = conn.uid("fetch", uid, "(BODY.PEEK[])")
                if typ != "OK" or not msg or not isinstance(msg[0], tuple):
                    continue

                def ack(uid=uid):
                    if c.get("mark_seen", True):
                        conn.uid("store", uid, "+FLAGS", "(\\Seen)")

                yield msg[0][1], ack
        finally:
            try:
                conn.logout()
            except Exception:
                pass


GRAPH = "https://graph.microsoft.com/v1.0"
MAX_GRAPH_MIME_BYTES = 5 * 1024 * 1024
MAX_GRAPH_DELTA_PAGES_PER_SCOPE = 10


class GraphDeltaSyncError(RuntimeError):
    """Safe Graph delta failure. Never includes response URLs or payloads."""

    def __init__(self, message: str, retry_after_seconds: float | None = None):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True, repr=False)
class GraphDeltaItem:
    graph_item_id: str
    internet_message_id: str | None
    received_at: str | None
    raw_mime: bytes | None = field(default=None, repr=False)
    error_code: str | None = None
    removed: bool = False
    before_cutoff: bool = False

    def __repr__(self) -> str:
        return ("GraphDeltaItem(graph_item_id='<redacted>', "
                f"error_code={self.error_code!r}, removed={self.removed}, "
                f"before_cutoff={self.before_cutoff})")


@dataclass(frozen=True, repr=False)
class GraphDeltaPage:
    tenant_id: str
    mailbox: str
    folder: str
    expected_revision: int
    request_url: str = field(repr=False)
    next_url: str = field(repr=False)
    state_kind: str
    initial_cutoff_utc: str
    items: tuple[GraphDeltaItem, ...] = field(repr=False)

    def __repr__(self) -> str:
        return ("GraphDeltaPage(tenant_id=<redacted>, "
                f"mailbox={self.mailbox!r}, folder={self.folder!r}, "
                f"expected_revision={self.expected_revision}, "
                f"state_kind={self.state_kind!r}, items={len(self.items)})")


def _canonical_tenant(value: str) -> str:
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise GraphDeltaSyncError("Configured Graph tenant identifier is invalid") from None
    if parsed.int == 0:
        raise GraphDeltaSyncError("Configured Graph tenant identifier is invalid")
    return str(parsed)


def _graph_initial_delta_url(mailbox: str, folder: str) -> str:
    query = urlencode({
        "$select": "id,internetMessageId,receivedDateTime,sentDateTime",
        "$top": "50",
    })
    return (f"{GRAPH}/users/{quote(mailbox, safe='@.')}/mailFolders/{quote(folder, safe='')}/"
            f"messages/delta?{query}")


def _graph_utc(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _retry_after_seconds(response: httpx.Response) -> float | None:
    milliseconds = response.headers.get("x-ms-retry-after-ms")
    value = response.headers.get("retry-after")
    try:
        if milliseconds is not None:
            delay = float(milliseconds) / 1000
        elif value is not None:
            try:
                delay = float(value)
            except ValueError:
                retry_at = parsedate_to_datetime(value)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                delay = (retry_at.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
        else:
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(delay) or delay < 0:
        return None
    # Keep Event.wait within the platform's accepted timeout range.
    return min(delay, threading.TIMEOUT_MAX)


def _report_source_failure(source, response: httpx.Response | None = None) -> None:
    callback = getattr(source, "on_error", None)
    if callback is not None:
        callback()
    retry_callback = getattr(source, "on_retry_after", None)
    delay = _retry_after_seconds(response) if response is not None else None
    if delay is not None and retry_callback is not None:
        retry_callback(delay)
    event("source_read_failed", logging.WARNING)


def graph_app_token(http: httpx.Client, c: dict) -> str:
    """App-only (client credentials) token for Microsoft Graph."""
    r = http.post(
        f"https://login.microsoftonline.com/{c['tenant_id']}/oauth2/v2.0/token",
        data={"client_id": c["client_id"], "client_secret": _secret(c["client_secret_env"]),
              "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"})
    r.raise_for_status()
    return r.json()["access_token"]


class GraphSource:
    """Reads the catch-all mailbox through Microsoft Graph using app (client credentials) auth."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.stop_event = None

    def _token(self, http: httpx.Client) -> str:
        return graph_app_token(http, self.cfg)

    def fetch(self) -> Iterator[Item]:
        c = self.cfg
        try:
            with httpx.Client(timeout=60) as http:
                http.headers["Authorization"] = f"Bearer {self._token(http)}"
                base = f"https://graph.microsoft.com/v1.0/users/{c['mailbox']}/mailFolders/{c.get('folder', 'inbox')}"
                url = f"{base}/messages?$filter=isRead eq false&$select=id&$top=50&$orderby=receivedDateTime"
                ids: list[str] = []
                while url and not (self.stop_event is not None and self.stop_event.is_set()):
                    response = http.get(url)
                    response.raise_for_status()
                    body = response.json()
                    ids.extend(m["id"] for m in body.get("value", []))
                    url = body.get("@odata.nextLink")
                log.info("Graph: %d unread message(s)", len(ids))
                for mid in ids:
                    if self.stop_event is not None and self.stop_event.is_set():
                        return
                    msg_url = f"https://graph.microsoft.com/v1.0/users/{c['mailbox']}/messages/{mid}"
                    raw = http.get(f"{msg_url}/$value")
                    raw.raise_for_status()

                    def ack(msg_url=msg_url):
                        try:
                            http.patch(msg_url, json={"isRead": True}).raise_for_status()
                        except httpx.HTTPStatusError as exc:
                            _report_source_failure(self, exc.response)
                            raise GraphDeltaSyncError(
                                "Graph acknowledgement failed", _retry_after_seconds(exc.response)
                            ) from None

                    yield raw.content, ack
        except httpx.HTTPStatusError as exc:
            _report_source_failure(self, exc.response)
        except httpx.HTTPError:
            _report_source_failure(self)


class GraphMailboxesSource:
    """Reads configured Graph mailboxes; exclusive mode skips staff and extra mailbox discovery.

    Delta polling changes no mailbox data. fetch() remains the legacy timestamp connector
    for direct callers; polling uses fetch_delta_pages() and tenant-scoped durable cursors.
    """

    FOLDERS = {"inbox": "receivedDateTime", "sentitems": "sentDateTime"}

    def __init__(self, cfg: dict, conn, mailboxes: list[str], transport: httpx.BaseTransport | None = None,
                 *, exclusive: bool = False):
        self.cfg = cfg
        self.conn = conn
        domains = {d.lower() for d in cfg.get("domains") or []}
        candidates = mailboxes if exclusive else [*mailboxes, *(cfg.get("extra_mailboxes") or [])]
        boxes = []
        for m in candidates:
            m = m.lower()
            if exclusive and domains and m.split("@")[-1] not in domains:
                raise GraphDeltaSyncError("Configured exclusive mailbox is outside graph.domains")
            if m not in boxes and (exclusive or not domains or m.split("@")[-1] in domains):
                boxes.append(m)
        if exclusive and not boxes:
            raise GraphDeltaSyncError("No exclusive Graph mailbox is configured")
        self.mailboxes = boxes
        self.exclusive = exclusive
        self.transport = transport
        self.stop_event = None

    def _cursor(self, mailbox: str, folder: str) -> str:
        row = self.conn.execute("SELECT last_seen FROM mail_cursors WHERE mailbox=? AND folder=?",
                                (mailbox, folder)).fetchone()
        if row:
            return row[0]
        start = datetime.now(timezone.utc) - timedelta(days=float(self.cfg.get("backfill_days", 1)))
        since = start.strftime("%Y-%m-%dT%H:%M:%SZ")
        # Pin the first window even if polling fails before any acknowledgement.
        self._save_cursor(mailbox, folder, since)
        return since

    def _save_cursor(self, mailbox: str, folder: str, value: str) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO mail_cursors(mailbox, folder, last_seen) VALUES (?,?,?) "
                              "ON CONFLICT(mailbox, folder) DO UPDATE SET last_seen=excluded.last_seen",
                              (mailbox, folder, value))

    def fetch(self) -> Iterator[Item]:
        folders = [f for f in self.cfg.get("folders", list(self.FOLDERS)) if f in self.FOLDERS]
        try:
            with httpx.Client(timeout=60, transport=self.transport) as http:
                http.headers["Authorization"] = f"Bearer {graph_app_token(http, self.cfg)}"
                for mailbox in self.mailboxes:
                    for folder in folders:
                        if self.stop_event is not None and self.stop_event.is_set():
                            return
                        field = self.FOLDERS[folder]
                        since = self._cursor(mailbox, folder)
                        url = (f"{GRAPH}/users/{mailbox}/mailFolders/{folder}/messages"
                               f"?$filter={field} ge {since}&$orderby={field} asc&$select=id,{field}&$top=50")
                        try:
                            while url and not (self.stop_event is not None and self.stop_event.is_set()):
                                response = http.get(url)
                                if response.status_code in (403, 404):
                                    _report_source_failure(self, response)
                                    break
                                response.raise_for_status()
                                body = response.json()
                                stop = False
                                for message in body.get("value", []):
                                    if self.stop_event is not None and self.stop_event.is_set():
                                        return
                                    raw = http.get(f"{GRAPH}/users/{mailbox}/messages/{message['id']}/$value")
                                    raw.raise_for_status()
                                    done = []

                                    def ack(mailbox=mailbox, folder=folder, ts=message[field], done=done):
                                        self._save_cursor(mailbox, folder, ts)
                                        done.append(True)

                                    yield raw.content, ack
                                    if not done:
                                        stop = True
                                        break
                                url = None if stop else body.get("@odata.nextLink")
                        except httpx.HTTPStatusError as exc:
                            _report_source_failure(self, exc.response)
                            break
                        except httpx.HTTPError:
                            _report_source_failure(self)
                            break
        except httpx.HTTPStatusError as exc:
            _report_source_failure(self, exc.response)
        except httpx.HTTPError:
            _report_source_failure(self)

    def _report_delta_error(self, retry_after_seconds: float | None = None) -> None:
        retry_callback = getattr(self, "on_retry_after", None)
        if retry_after_seconds is not None and retry_callback is not None:
            retry_callback(retry_after_seconds)
        _report_source_failure(self)

    def _ensure_tenant_cursor(self, tenant_id: str, mailbox: str, folder: str):
        from .graph_delta_cursor import initialize_tenant_cursor_in_transaction, load_tenant_cursor_state

        state = load_tenant_cursor_state(self.conn, tenant_id, mailbox, folder)
        if state is not None:
            return state
        if self.conn.in_transaction:
            raise GraphDeltaSyncError("Graph cursor initialization requires an idle database connection")
        try:
            backfill_days = float(self.cfg.get("backfill_days", 1))
        except (TypeError, ValueError, OverflowError):
            raise GraphDeltaSyncError("Configured Graph backfill interval is invalid") from None
        if not math.isfinite(backfill_days) or backfill_days < 0:
            raise GraphDeltaSyncError("Configured Graph backfill interval is invalid")
        cutoff = (datetime.now(timezone.utc) - timedelta(days=backfill_days)).replace(microsecond=0)
        cutoff_text = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
        initial_url = _graph_initial_delta_url(mailbox, folder)
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            state = load_tenant_cursor_state(self.conn, tenant_id, mailbox, folder)
            if state is None:
                state = initialize_tenant_cursor_in_transaction(
                    self.conn, tenant_id, mailbox, folder,
                    cursor_url=initial_url, initial_cutoff_utc=cutoff_text,
                )
            self.conn.commit()
            return state
        except BaseException:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    @staticmethod
    def _request(http: httpx.Client, url: str):
        try:
            return http.get(url)
        except httpx.HTTPError:
            raise GraphDeltaSyncError("Graph request failed; cursor was not advanced") from None

    @staticmethod
    def _retrieve_message(http: httpx.Client, url: str) -> tuple[str | None, bytes | None]:
        """Read at most the quarantine size limit plus one byte from Graph."""
        try:
            with http.stream("GET", url) as response:
                if response.status_code == 403:
                    return "SOURCE_ITEM_FORBIDDEN", None
                if response.status_code == 404:
                    return "SOURCE_ITEM_UNAVAILABLE", None
                if response.status_code >= 400:
                    raise GraphDeltaSyncError(
                        "Graph message retrieval failed; cursor was not advanced",
                        _retry_after_seconds(response),
                    )
                payload = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    if len(payload) + len(chunk) > MAX_GRAPH_MIME_BYTES:
                        return "SOURCE_PAYLOAD_TOO_LARGE", None
                    payload.extend(chunk)
                return None, bytes(payload)
        except httpx.HTTPError:
            raise GraphDeltaSyncError("Graph message retrieval failed; cursor was not advanced") from None

    def _fetch_delta_scope(self, http: httpx.Client, tenant_id: str,
                           mailbox: str, folder: str) -> Iterator[GraphDeltaPage]:
        from .graph_delta_cursor import (
            CursorKind,
            compare_and_swap_tenant_cursor_in_transaction,
            load_tenant_cursor_state,
            validate_cursor_url,
        )

        state = self._ensure_tenant_cursor(tenant_id, mailbox, folder)
        resync_attempted = state.state_kind is CursorKind.RESYNC
        processed_pages = 0
        while True:
            if self.stop_event is not None and self.stop_event.is_set():
                return
            request_url = validate_cursor_url(state.cursor_url, mailbox, folder)
            response = self._request(http, request_url)
            if response.status_code == 410:
                if resync_attempted:
                    raise GraphDeltaSyncError("Graph delta state remains expired; cursor was not advanced")
                reset_url = _graph_initial_delta_url(mailbox, folder)
                if self.conn.in_transaction:
                    raise GraphDeltaSyncError("Graph resynchronization requires an idle database connection")
                try:
                    self.conn.execute("BEGIN IMMEDIATE")
                    current = load_tenant_cursor_state(self.conn, tenant_id, mailbox, folder)
                    if current is None or current.revision != state.revision or current.cursor_url != state.cursor_url:
                        raise GraphDeltaSyncError("Graph cursor changed during resynchronization")
                    state = compare_and_swap_tenant_cursor_in_transaction(
                        self.conn, tenant_id, mailbox, folder,
                        expected_revision=state.revision,
                        new_state=CursorKind.RESYNC,
                        cursor_url=reset_url,
                    )
                    self.conn.commit()
                except BaseException:
                    if self.conn.in_transaction:
                        self.conn.rollback()
                    raise
                resync_attempted = True
                continue
            if response.status_code in (403, 404) or response.status_code >= 400:
                raise GraphDeltaSyncError(
                    "Graph delta request failed; cursor was not advanced",
                    _retry_after_seconds(response),
                )
            try:
                body = response.json()
            except (ValueError, TypeError):
                raise GraphDeltaSyncError("Graph returned an invalid delta page") from None
            if not isinstance(body, dict) or not isinstance(body.get("value"), list):
                raise GraphDeltaSyncError("Graph returned an invalid delta page")

            items: list[GraphDeltaItem] = []
            cutoff = _graph_utc(state.initial_cutoff_utc)
            if cutoff is None:
                raise GraphDeltaSyncError("Stored Graph cutoff is invalid")
            for item in body["value"]:
                if self.stop_event is not None and self.stop_event.is_set():
                    return
                if not isinstance(item, dict):
                    raise GraphDeltaSyncError("Graph returned an invalid message record")
                graph_id = item.get("id")
                if not isinstance(graph_id, str) or not graph_id or any(ord(ch) < 0x20 for ch in graph_id):
                    raise GraphDeltaSyncError("Graph returned an invalid message identity")
                internet_id = item.get("internetMessageId")
                if not isinstance(internet_id, str) or not internet_id.strip():
                    internet_id = None
                if "@removed" in item:
                    items.append(GraphDeltaItem(graph_id, internet_id, None, removed=True))
                    continue
                received = item.get(self.FOLDERS[folder])
                received_dt = _graph_utc(received)
                if received_dt is None:
                    items.append(GraphDeltaItem(
                        graph_id, internet_id, received if isinstance(received, str) else None,
                        error_code="SOURCE_IDENTITY_INVALID",
                    ))
                    continue
                if received_dt < cutoff:
                    items.append(GraphDeltaItem(
                        graph_id, internet_id, received, before_cutoff=True,
                    ))
                    continue
                item_url = (f"{GRAPH}/users/{quote(mailbox, safe='@.')}/messages/"
                            f"{quote(graph_id, safe='')}/$value")
                item_error, raw_mime = self._retrieve_message(http, item_url)
                items.append(GraphDeltaItem(
                    graph_id, internet_id, received,
                    raw_mime=raw_mime, error_code=item_error,
                ))

            next_url = body.get("@odata.nextLink")
            delta_url = body.get("@odata.deltaLink")
            target_url = next_url if isinstance(next_url, str) else delta_url
            if not isinstance(target_url, str) or not target_url:
                raise GraphDeltaSyncError("Graph delta page did not include a continuation state")
            validate_cursor_url(target_url, mailbox, folder)
            target_kind = CursorKind.NEXT if isinstance(next_url, str) else CursorKind.DELTA
            page = GraphDeltaPage(
                tenant_id=tenant_id,
                mailbox=mailbox,
                folder=folder,
                expected_revision=state.revision,
                request_url=request_url,
                next_url=target_url,
                state_kind=target_kind.value,
                initial_cutoff_utc=state.initial_cutoff_utc,
                items=tuple(items),
            )
            yield page
            advanced = load_tenant_cursor_state(self.conn, tenant_id, mailbox, folder)
            if advanced is None or advanced.revision == state.revision:
                raise GraphDeltaSyncError("Graph page was not durably acknowledged")
            if advanced.cursor_url == request_url:
                raise GraphDeltaSyncError("Graph continuation did not advance")
            state = advanced
            processed_pages += 1
            if self.stop_event is not None and self.stop_event.is_set():
                return
            if (state.state_kind is CursorKind.DELTA
                    or processed_pages >= MAX_GRAPH_DELTA_PAGES_PER_SCOPE):
                return

    def fetch_delta_pages(self) -> Iterator[GraphDeltaPage]:
        """Yield durable page candidates for tenant-scoped delta ingestion.

        The consumer must atomically store each page and CAS its cursor before
        requesting the next page. Opaque URLs are used exactly as returned.
        """
        try:
            tenant_id = _canonical_tenant(self.cfg["tenant_id"])
            folders = [f for f in self.cfg.get("folders", list(self.FOLDERS)) if f in self.FOLDERS]
            with httpx.Client(timeout=60, transport=self.transport) as http:
                try:
                    http.headers["Authorization"] = f"Bearer {graph_app_token(http, self.cfg)}"
                except httpx.HTTPStatusError as exc:
                    raise GraphDeltaSyncError(
                        "Graph authentication failed",
                        _retry_after_seconds(exc.response),
                    ) from None
                except Exception:
                    raise GraphDeltaSyncError("Graph authentication failed") from None
                http.headers["Prefer"] = 'IdType="ImmutableId"'
                for mailbox in self.mailboxes:
                    for folder in folders:
                        if self.stop_event is not None and self.stop_event.is_set():
                            return
                        try:
                            yield from self._fetch_delta_scope(http, tenant_id, mailbox, folder)
                        except GraphDeltaSyncError as exc:
                            self._report_delta_error(exc.retry_after_seconds)
                            continue
                        except Exception:
                            # A malformed persisted cursor or local storage issue
                            # must not reveal URL data or stop unrelated scopes.
                            self._report_delta_error()
                            continue
        except GraphDeltaSyncError as exc:
            self._report_delta_error(exc.retry_after_seconds)
        except Exception:
            # Keep credentials, URLs and Graph response bodies out of diagnostics.
            self._report_delta_error()


def build_source(cfg: dict, conn=None, mailboxes: list[str] | None = None):
    kind = cfg.get("mail_source", "imap")
    if kind == "imap":
        return ImapSource(cfg["imap"])
    if kind == "graph":
        return GraphSource(cfg["graph"])
    if kind in ("graph_mailboxes", "graph_delta"):
        if conn is None:
            raise ValueError(f"{kind} needs the database connection")
        if kind == "graph_delta":
            from .config import configured_graph_delta_mailboxes
            selected = configured_graph_delta_mailboxes(cfg)
            return GraphMailboxesSource(cfg["graph"], conn, selected, exclusive=True)
        if mailboxes is None:
            mailboxes = [r[0] for r in conn.execute("SELECT email FROM staff WHERE active=1")]
        return GraphMailboxesSource(cfg["graph"], conn, mailboxes)
    raise ValueError(f"unknown mail_source {kind!r} (use imap, graph, graph_mailboxes or graph_delta)")
