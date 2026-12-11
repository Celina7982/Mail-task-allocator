"""Transactional, versioned Graph message-delta cursor state.

This module manages persisted cursor state only. Callers own transactions and
network activity; opaque Graph URLs are validated and never logged here.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from uuid import UUID
from urllib.parse import unquote, urlsplit

CURSOR_VERSION = 1
GRAPH_HOST = "graph.microsoft.com"
GRAPH_API_VERSION = "v1.0"


class GraphDeltaCursorError(ValueError):
    """Base error with messages that never contain opaque cursor URLs."""


class CursorTransactionRequiredError(GraphDeltaCursorError):
    """A mutating helper was called without an active caller transaction."""


class CursorConflictError(GraphDeltaCursorError):
    """The cursor revision is stale or a concurrent writer holds a conflict."""


class CursorStateError(GraphDeltaCursorError):
    """The requested state transition or stored state is invalid."""


class UnsupportedCursorVersionError(CursorStateError):
    """The persisted cursor version is not supported by this module."""


class CursorUrlError(GraphDeltaCursorError):
    """A Graph cursor URL is malformed or outside its approved scope."""


class CursorKind(str, Enum):
    INITIAL = "INITIAL"
    NEXT = "NEXT"
    DELTA = "DELTA"
    RESYNC = "RESYNC"


@dataclass(frozen=True, repr=False)
class CursorState:
    mailbox: str
    folder: str
    state_version: int | None
    state_kind: CursorKind | None
    cursor_url: str | None
    revision: int
    last_seen: str

    @property
    def is_legacy(self) -> bool:
        return self.state_version is None

    def __repr__(self) -> str:
        kind = self.state_kind.value if self.state_kind is not None else None
        return (
            "CursorState("
            f"mailbox={self.mailbox!r}, folder={self.folder!r}, "
            f"state_version={self.state_version!r}, state_kind={kind!r}, "
            "cursor_url='<redacted>', "
            f"revision={self.revision!r}, last_seen={self.last_seen!r})"
        )


@dataclass(frozen=True, repr=False)
class TenantCursorState:
    """Immutable tenant-scoped cursor; its repr never includes the opaque URL."""

    tenant_id: str
    mailbox: str
    folder: str
    state_version: int
    state_kind: CursorKind
    cursor_url: str
    revision: int
    initial_cutoff_utc: str
    active_cycle_cutoff_utc: str
    resync_generation: int
    created_at: str
    updated_at: str

    def __repr__(self) -> str:
        return (
            "TenantCursorState("
            f"tenant_id={self.tenant_id!r}, mailbox={self.mailbox!r}, folder={self.folder!r}, "
            f"state_version={self.state_version}, state_kind={self.state_kind.value!r}, "
            "cursor_url='<redacted>', "
            f"revision={self.revision}, initial_cutoff_utc={self.initial_cutoff_utc!r}, "
            f"active_cycle_cutoff_utc={self.active_cycle_cutoff_utc!r}, "
            f"resync_generation={self.resync_generation})"
        )


_ALLOWED_TRANSITIONS = {
    CursorKind.INITIAL: frozenset({CursorKind.NEXT, CursorKind.DELTA, CursorKind.RESYNC}),
    CursorKind.NEXT: frozenset({CursorKind.NEXT, CursorKind.DELTA, CursorKind.RESYNC}),
    CursorKind.DELTA: frozenset({CursorKind.NEXT, CursorKind.DELTA, CursorKind.RESYNC}),
    CursorKind.RESYNC: frozenset({CursorKind.NEXT, CursorKind.DELTA, CursorKind.RESYNC}),
}
_BAD_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_CANONICAL_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")


def canonical_tenant_id(tenant_id: str) -> str:
    """Validate a non-nil UUID tenant identifier and return lowercase canonical form."""
    if not isinstance(tenant_id, str) or not tenant_id or tenant_id.strip() != tenant_id:
        raise CursorStateError("Invalid tenant identifier")
    try:
        parsed = UUID(tenant_id)
    except (ValueError, AttributeError):
        raise CursorStateError("Invalid tenant identifier") from None
    if parsed.int == 0:
        raise CursorStateError("Invalid tenant identifier")
    return str(parsed)


def _canonical_utc(value: str, label: str) -> str:
    if not isinstance(value, str) or not _CANONICAL_UTC.fullmatch(value):
        raise CursorStateError(f"Invalid {label}; expected canonical UTC timestamp")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise CursorStateError(f"Invalid {label}; expected canonical UTC timestamp") from None
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != value:
        raise CursorStateError(f"Invalid {label}; expected canonical UTC timestamp")
    return value


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _require_scope(mailbox: str, folder: str) -> None:
    for label, value in (("mailbox", mailbox), ("folder", folder)):
        if (not isinstance(value, str) or not value or value.strip() != value
                or any(ord(ch) < 0x20 or ch.isspace() for ch in value)
                or any(ch in value for ch in "/\\?#")):
            raise CursorUrlError(f"Invalid Graph cursor {label} scope")


def validate_cursor_url(url: str, mailbox: str, folder: str) -> str:
    """Validate an opaque v1.0 message-delta URL and return it unchanged."""
    _require_scope(mailbox, folder)
    if not isinstance(url, str) or not url or any(ord(ch) < 0x21 or ord(ch) == 0x7f for ch in url):
        raise CursorUrlError("Invalid Graph cursor URL")
    if "#" in url or "\\" in url or _BAD_PERCENT.search(url):
        raise CursorUrlError("Invalid Graph cursor URL")
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise CursorUrlError("Invalid Graph cursor URL") from None

    if parsed.scheme.lower() != "https" or hostname is None or hostname.lower() != GRAPH_HOST:
        raise CursorUrlError("Graph cursor URL host is not approved")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise CursorUrlError("Graph cursor URL credentials are not allowed")
    if port not in (None, 443):
        raise CursorUrlError("Graph cursor URL port is not approved")
    if parsed.fragment:
        raise CursorUrlError("Graph cursor URL fragments are not allowed")

    segments = parsed.path.split("/")
    if len(segments) != 8 or segments[0] != "":
        raise CursorUrlError("Graph cursor URL path is outside mailbox scope")
    try:
        decoded = [unquote(segment, errors="strict") for segment in segments[1:]]
    except (UnicodeDecodeError, ValueError):
        raise CursorUrlError("Graph cursor URL path is malformed") from None
    expected = [GRAPH_API_VERSION, "users", mailbox, "mailFolders", folder, "messages", "delta"]
    if decoded != expected:
        raise CursorUrlError("Graph cursor URL path is outside mailbox scope")
    return url


def _active_transaction(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise CursorTransactionRequiredError(
            "Graph cursor mutation requires an active caller transaction"
        )


def _row_to_state(row, mailbox: str, folder: str) -> CursorState:
    version = row["state_version"]
    kind_value = row["state_kind"]
    url = row["cursor_url"]
    revision = row["revision"]
    last_seen = row["last_seen"]
    if version is None and kind_value is None and url is None:
        if type(revision) is not int or revision < 0:
            raise CursorStateError("Invalid legacy cursor revision")
        return CursorState(mailbox, folder, None, None, None, revision, last_seen)
    if type(version) is not int or version != CURSOR_VERSION:
        raise UnsupportedCursorVersionError("Unsupported Graph cursor version")
    try:
        kind = CursorKind(kind_value)
    except (ValueError, TypeError):
        raise CursorStateError("Invalid Graph cursor state") from None
    if type(revision) is not int or revision < 0:
        raise CursorStateError("Invalid Graph cursor revision")
    if url is None:
        raise CursorStateError("Graph cursor URL is missing")
    validate_cursor_url(url, mailbox, folder)
    return CursorState(mailbox, folder, version, kind, url, revision, last_seen)


def load_cursor_state(conn: sqlite3.Connection, mailbox: str, folder: str) -> CursorState | None:
    """Read a cursor; legacy timestamp rows are returned unchanged as legacy."""
    _require_scope(mailbox, folder)
    row = conn.execute(
        "SELECT mailbox,folder,last_seen,state_version,state_kind,cursor_url,revision "
        "FROM mail_cursors WHERE mailbox=? AND folder=?",
        (mailbox, folder),
    ).fetchone()
    if row is None:
        return None
    return _row_to_state(row, mailbox, folder)


def initialize_cursor_in_transaction(
    conn: sqlite3.Connection,
    mailbox: str,
    folder: str,
    *,
    cursor_url: str,
    last_seen: str,
) -> CursorState:
    """Explicitly initialize a delta cursor without converting legacy rows.

    ``last_seen`` is retained as a compatibility field; this module assigns no
    backfill or resynchronization cutoff semantics to it.
    """
    _active_transaction(conn)
    _require_scope(mailbox, folder)
    if not isinstance(last_seen, str) or not last_seen:
        raise CursorStateError("A compatibility timestamp value is required")
    validate_cursor_url(cursor_url, mailbox, folder)
    if load_cursor_state(conn, mailbox, folder) is not None:
        raise CursorConflictError("Graph cursor already exists")
    try:
        conn.execute(
            "INSERT INTO mail_cursors(mailbox,folder,last_seen,state_version,state_kind,cursor_url,revision) "
            "VALUES (?,?,?,?,?,?,0)",
            (mailbox, folder, last_seen, CURSOR_VERSION, CursorKind.INITIAL.value, cursor_url),
        )
    except sqlite3.IntegrityError:
        raise CursorConflictError("Graph cursor initialization conflict") from None
    return load_cursor_state(conn, mailbox, folder)


def compare_and_swap_cursor_in_transaction(
    conn: sqlite3.Connection,
    mailbox: str,
    folder: str,
    *,
    expected_revision: int,
    new_state: CursorKind | str,
    cursor_url: str,
) -> CursorState:
    """Apply one revision-checked transition inside the caller transaction."""
    _active_transaction(conn)
    _require_scope(mailbox, folder)
    if type(expected_revision) is not int or expected_revision < 0:
        raise CursorStateError("Invalid expected Graph cursor revision")
    try:
        target = CursorKind(new_state)
    except (ValueError, TypeError):
        raise CursorStateError("Invalid Graph cursor state") from None
    validate_cursor_url(cursor_url, mailbox, folder)

    current = load_cursor_state(conn, mailbox, folder)
    if current is None:
        raise CursorConflictError("Graph cursor does not exist")
    if current.is_legacy:
        raise CursorStateError("Legacy timestamp cursor requires explicit initialization")
    if current.revision != expected_revision:
        raise CursorConflictError("Stale Graph cursor revision")
    if target not in _ALLOWED_TRANSITIONS[current.state_kind]:
        raise CursorStateError("Invalid Graph cursor state transition")

    try:
        cursor = conn.execute(
            "UPDATE mail_cursors SET state_version=?,state_kind=?,cursor_url=?,revision=revision+1 "
            "WHERE mailbox=? AND folder=? AND state_version=? AND revision=?",
            (CURSOR_VERSION, target.value, cursor_url, mailbox, folder,
             CURSOR_VERSION, expected_revision),
        )
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise CursorConflictError("Graph cursor write conflict; retry transaction") from None
        raise
    if cursor.rowcount != 1:
        raise CursorConflictError("Stale Graph cursor revision")
    return load_cursor_state(conn, mailbox, folder)


def _tenant_row_to_state(row, tenant_id: str, mailbox: str, folder: str) -> TenantCursorState:
    """Validate every persisted value before exposing it to a tenant-aware caller."""
    try:
        stored_tenant = canonical_tenant_id(row["tenant_id"])
        stored_mailbox = row["mailbox"]
        stored_folder = row["folder"]
        version = row["state_version"]
        kind = CursorKind(row["state_kind"])
        cursor_url = row["cursor_url"]
        revision = row["revision"]
        initial_cutoff = row["initial_cutoff_utc"]
        active_cutoff = row["active_cycle_cutoff_utc"]
        resync_generation = row["resync_generation"]
        created_at = row["created_at"]
        updated_at = row["updated_at"]
    except (KeyError, IndexError, TypeError):
        raise CursorStateError("Invalid persisted tenant cursor state") from None
    except ValueError:
        raise CursorStateError("Invalid persisted tenant cursor state") from None

    if (stored_tenant != tenant_id or stored_mailbox != mailbox or stored_folder != folder):
        raise CursorStateError("Persisted tenant cursor identity mismatch")
    if type(version) is not int or version != CURSOR_VERSION:
        raise UnsupportedCursorVersionError("Unsupported tenant cursor version")
    if type(revision) is not int or revision < 0:
        raise CursorStateError("Invalid tenant cursor revision")
    if type(resync_generation) is not int or resync_generation < 0:
        raise CursorStateError("Invalid tenant cursor resync generation")
    initial_cutoff = _canonical_utc(initial_cutoff, "initial cutoff")
    active_cutoff = _canonical_utc(active_cutoff, "active cycle cutoff")
    if active_cutoff > initial_cutoff:
        raise CursorStateError("Persisted active cutoff exceeds initial cutoff")
    if not isinstance(created_at, str) or not created_at.strip():
        raise CursorStateError("Invalid tenant cursor creation timestamp")
    if not isinstance(updated_at, str) or not updated_at.strip():
        raise CursorStateError("Invalid tenant cursor update timestamp")
    if not isinstance(cursor_url, str) or not cursor_url:
        raise CursorStateError("Persisted tenant cursor URL is missing")
    validate_cursor_url(cursor_url, mailbox, folder)
    return TenantCursorState(
        tenant_id=stored_tenant,
        mailbox=stored_mailbox,
        folder=stored_folder,
        state_version=version,
        state_kind=kind,
        cursor_url=cursor_url,
        revision=revision,
        initial_cutoff_utc=initial_cutoff,
        active_cycle_cutoff_utc=active_cutoff,
        resync_generation=resync_generation,
        created_at=created_at,
        updated_at=updated_at,
    )


def load_tenant_cursor_state(
    conn: sqlite3.Connection,
    tenant_id: str,
    mailbox: str,
    folder: str,
) -> TenantCursorState | None:
    """Load only the explicitly identified tenant/mailbox/folder delta cursor.

    This interface never reads or falls back to the legacy timestamp cursor table.
    """
    tenant = canonical_tenant_id(tenant_id)
    _require_scope(mailbox, folder)
    row = conn.execute(
        "SELECT tenant_id,mailbox,folder,state_version,state_kind,cursor_url,revision,"
        "initial_cutoff_utc,active_cycle_cutoff_utc,resync_generation,created_at,updated_at "
        "FROM graph_delta_cursors WHERE tenant_id=? AND mailbox=? AND folder=?",
        (tenant, mailbox, folder),
    ).fetchone()
    if row is None:
        return None
    return _tenant_row_to_state(row, tenant, mailbox, folder)


def initialize_tenant_cursor_in_transaction(
    conn: sqlite3.Connection,
    tenant_id: str,
    mailbox: str,
    folder: str,
    *,
    cursor_url: str,
    initial_cutoff_utc: str,
) -> TenantCursorState:
    """Insert a new tenant cursor at revision/generation zero in caller transaction."""
    _active_transaction(conn)
    tenant = canonical_tenant_id(tenant_id)
    _require_scope(mailbox, folder)
    cutoff = _canonical_utc(initial_cutoff_utc, "initial cutoff")
    validate_cursor_url(cursor_url, mailbox, folder)
    timestamp = _utc_now()
    try:
        conn.execute(
            "INSERT INTO graph_delta_cursors(tenant_id,mailbox,folder,state_version,state_kind,"
            "cursor_url,revision,initial_cutoff_utc,active_cycle_cutoff_utc,resync_generation,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (tenant, mailbox, folder, CURSOR_VERSION, CursorKind.INITIAL.value, cursor_url,
             0, cutoff, cutoff, 0, timestamp, timestamp),
        )
    except sqlite3.IntegrityError:
        raise CursorConflictError("Tenant cursor initialization conflict") from None
    state = load_tenant_cursor_state(conn, tenant, mailbox, folder)
    if state is None:
        raise CursorStateError("Tenant cursor initialization did not persist")
    return state


def compare_and_swap_tenant_cursor_in_transaction(
    conn: sqlite3.Connection,
    tenant_id: str,
    mailbox: str,
    folder: str,
    *,
    expected_revision: int,
    new_state: CursorKind | str,
    cursor_url: str,
) -> TenantCursorState:
    """Advance one tenant cursor by revision-checked UPDATE in caller transaction.

    Cutoffs never change through CAS. A transition into RESYNC from any other
    state increments the generation once. RESYNC-to-RESYNC repeats the current
    cycle and does not increment it; leave RESYNC before starting another cycle.
    """
    _active_transaction(conn)
    tenant = canonical_tenant_id(tenant_id)
    _require_scope(mailbox, folder)
    if type(expected_revision) is not int or expected_revision < 0:
        raise CursorStateError("Invalid expected tenant cursor revision")
    try:
        target = CursorKind(new_state)
    except (ValueError, TypeError):
        raise CursorStateError("Invalid tenant cursor state") from None
    validate_cursor_url(cursor_url, mailbox, folder)

    current = load_tenant_cursor_state(conn, tenant, mailbox, folder)
    if current is None:
        raise CursorConflictError("Tenant cursor does not exist")
    if current.revision != expected_revision:
        raise CursorConflictError("Stale tenant cursor revision")
    if target not in _ALLOWED_TRANSITIONS[current.state_kind]:
        raise CursorStateError("Invalid tenant cursor state transition")

    generation = current.resync_generation
    if target is CursorKind.RESYNC and current.state_kind is not CursorKind.RESYNC:
        generation += 1
    timestamp = _utc_now()
    try:
        changed = conn.execute(
            "UPDATE graph_delta_cursors SET state_version=?,state_kind=?,cursor_url=?,"
            "revision=revision+1,resync_generation=?,updated_at=? "
            "WHERE tenant_id=? AND mailbox=? AND folder=? AND state_version=? AND revision=?",
            (CURSOR_VERSION, target.value, cursor_url, generation, timestamp, tenant, mailbox,
             folder, CURSOR_VERSION, expected_revision),
        )
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise CursorConflictError("Tenant cursor write conflict; retry transaction") from None
        raise
    except sqlite3.IntegrityError:
        raise CursorStateError("Tenant cursor update rejected by persisted constraints") from None
    if changed.rowcount != 1:
        raise CursorConflictError("Stale tenant cursor revision")
    state = load_tenant_cursor_state(conn, tenant, mailbox, folder)
    if state is None:
        raise CursorStateError("Tenant cursor update did not persist")
    return state
