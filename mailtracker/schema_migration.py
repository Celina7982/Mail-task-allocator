"""Canonical SQLite definitions and caller-transaction schema primitives.

This module has no startup, filesystem, restore, or authorization policy.
Transformation primitives require an active caller-owned transaction and never
commit or roll it back.
"""
from __future__ import annotations

import sqlite3

from .schema_identity import (
    APPLICATION_ID,
    CURRENT_SCHEMA_FINGERPRINT,
    CURRENT_SCHEMA_VERSION,
    SchemaIdentity,
    SchemaIdentityError,
    SchemaIdentityKind,
    fingerprint_schema,
    inspect_schema_identity,
    require_current_schema_identity,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS staff (
    email TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    title TEXT,
    department TEXT,
    job_description TEXT,
    functions TEXT,
    aliases TEXT,
    manager TEXT,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS users (
    email TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS emails (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT UNIQUE NOT NULL,
    thread_id TEXT,
    sender TEXT,
    sender_name TEXT,
    recipients TEXT,
    subject TEXT,
    received_at TEXT,
    body TEXT,
    processed_at TEXT,
    engine TEXT,
    actionable INTEGER,
    summary TEXT,
    error TEXT,
    to_json TEXT,
    cc_json TEXT,
    delivered_to_json TEXT,
    attachments_json TEXT,
    is_automated INTEGER,
    recovery_version INTEGER NOT NULL DEFAULT 0,
    recovery_state TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT,
    next_retry_at TEXT,
    error_code TEXT
);
CREATE INDEX IF NOT EXISTS idx_emails_thread ON emails(thread_id);
CREATE INDEX IF NOT EXISTS idx_emails_recovery
    ON emails(recovery_state, next_retry_at, id)
    WHERE recovery_version > 0 AND processed_at IS NULL;
CREATE TABLE IF NOT EXISTS email_processing_reservations (
    email_id INTEGER PRIMARY KEY
        REFERENCES emails(id) ON DELETE CASCADE,
    reservation_token TEXT NOT NULL UNIQUE
        CHECK (length(reservation_token) > 0),
    reserved_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    CHECK (expires_at > reserved_at)
);
CREATE INDEX IF NOT EXISTS idx_email_reservation_expiry
    ON email_processing_reservations(expires_at);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    staff_email TEXT NOT NULL REFERENCES staff(email),
    email_id INTEGER REFERENCES emails(id),
    thread_id TEXT,
    title TEXT NOT NULL,
    description TEXT,
    requester TEXT,
    category TEXT,
    priority TEXT NOT NULL DEFAULT 'normal',
    status TEXT NOT NULL DEFAULT 'open',
    estimated_hours REAL NOT NULL DEFAULT 2,
    created_at TEXT NOT NULL,
    planned_start TEXT,
    due_date TEXT NOT NULL,
    due_source TEXT,
    due_reason TEXT,
    at_risk INTEGER NOT NULL DEFAULT 0,
    completed_at TEXT,
    updated_at TEXT,
    needs_delegation INTEGER NOT NULL DEFAULT 0,
    suggested_email TEXT,
    delegated_by TEXT,
    delegated_at TEXT,
    allocation_note TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_staff ON tasks(staff_email, status);
CREATE TABLE IF NOT EXISTS task_members (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    staff_email TEXT NOT NULL REFERENCES staff(email),
    added_by TEXT,
    added_at TEXT,
    PRIMARY KEY (task_id, staff_email)
);
CREATE INDEX IF NOT EXISTS idx_members_staff ON task_members(staff_email);
CREATE TABLE IF NOT EXISTS leave (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    staff_email TEXT NOT NULL REFERENCES staff(email),
    start_date TEXT NOT NULL,
    end_date TEXT,                 -- NULL = open-ended (out-of-office with no end date)
    reason TEXT,
    source TEXT NOT NULL DEFAULT 'manual',   -- manual | outlook
    created_by TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_leave_staff ON leave(staff_email);
CREATE TABLE IF NOT EXISTS mail_cursors (
    mailbox TEXT NOT NULL,
    folder TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    state_version INTEGER CHECK (state_version IS NULL OR state_version >= 1),
    state_kind TEXT CHECK (state_kind IS NULL OR state_kind IN ('INITIAL','NEXT','DELTA','RESYNC')),
    cursor_url TEXT,
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    PRIMARY KEY (mailbox, folder)
);
CREATE TRIGGER IF NOT EXISTS trg_mail_cursors_state_insert
BEFORE INSERT ON mail_cursors
WHEN (NEW.state_version IS NOT NULL AND NEW.state_version < 1)
  OR (NEW.state_kind IS NOT NULL AND NEW.state_kind NOT IN ('INITIAL','NEXT','DELTA','RESYNC'))
  OR NEW.revision < 0
BEGIN
    SELECT RAISE(ABORT, 'invalid mail cursor state');
END;
CREATE TRIGGER IF NOT EXISTS trg_mail_cursors_state_update
BEFORE UPDATE OF state_version, state_kind, revision ON mail_cursors
WHEN (NEW.state_version IS NOT NULL AND NEW.state_version < 1)
  OR (NEW.state_kind IS NOT NULL AND NEW.state_kind NOT IN ('INITIAL','NEXT','DELTA','RESYNC'))
  OR NEW.revision < 0
BEGIN
    SELECT RAISE(ABORT, 'invalid mail cursor state');
END;
CREATE TABLE IF NOT EXISTS email_quarantine (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    folder TEXT NOT NULL,
    graph_item_id TEXT NOT NULL,
    internet_message_id TEXT,
    status TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN','REPROCESSING','RESOLVED','DISMISSED')),
    error_code TEXT NOT NULL
        CHECK (error_code IN ('MIME_PARSE_FAILED','RECOVERY_METADATA_INVALID',
            'RECOVERY_VERSION_UNSUPPORTED','SOURCE_ITEM_UNAVAILABLE',
            'SOURCE_ITEM_FORBIDDEN','SOURCE_PAYLOAD_TOO_LARGE','RAW_QUOTA_EXCEEDED',
            'SOURCE_IDENTITY_INVALID')),
    occurrence_count INTEGER NOT NULL DEFAULT 1 CHECK (occurrence_count > 0),
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    raw_mime BLOB,
    raw_sha256 TEXT,
    raw_size INTEGER,
    reviewer_email TEXT REFERENCES staff(email) ON DELETE RESTRICT,
    reviewed_at TEXT,
    resolution_code TEXT CHECK (resolution_code IS NULL OR resolution_code IN
        ('REPROCESSED','DISMISSED','CONTENT_UNAVAILABLE','DUPLICATE_CONFIRMED')),
    UNIQUE (tenant, mailbox, folder, graph_item_id),
    CHECK ((raw_mime IS NULL AND raw_sha256 IS NULL AND raw_size IS NULL)
        OR (raw_mime IS NOT NULL AND typeof(raw_mime)='blob'
            AND raw_sha256 IS NOT NULL AND length(raw_sha256)=64
            AND raw_size IS NOT NULL AND raw_size=length(raw_mime)
            AND raw_size BETWEEN 0 AND 5242880)),
    CHECK ((reviewer_email IS NULL AND reviewed_at IS NULL)
        OR (reviewer_email IS NOT NULL AND reviewed_at IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_email_quarantine_status_first_seen
    ON email_quarantine(status, first_seen_at, id);
CREATE TABLE IF NOT EXISTS source_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    folder TEXT NOT NULL,
    graph_item_id TEXT NOT NULL,
    internet_message_id TEXT,
    email_id INTEGER REFERENCES emails(id) ON DELETE RESTRICT,
    quarantine_id INTEGER REFERENCES email_quarantine(id) ON DELETE RESTRICT,
    status TEXT NOT NULL CHECK (status IN ('STORED','QUARANTINED','IGNORED','TOMBSTONED')),
    observed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    removed_at TEXT,
    UNIQUE (tenant, mailbox, folder, graph_item_id),
    CHECK (
        (status='STORED' AND email_id IS NOT NULL AND quarantine_id IS NULL AND removed_at IS NULL)
        OR (status='QUARANTINED' AND email_id IS NULL AND quarantine_id IS NOT NULL AND removed_at IS NULL)
        OR (status='IGNORED' AND email_id IS NULL AND quarantine_id IS NULL AND removed_at IS NULL)
        OR (status='TOMBSTONED' AND quarantine_id IS NULL AND removed_at IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_source_messages_email ON source_messages(email_id, status);
CREATE INDEX IF NOT EXISTS idx_source_messages_quarantine ON source_messages(quarantine_id, status);
CREATE INDEX IF NOT EXISTS idx_source_messages_status_observed ON source_messages(status, observed_at, id);
CREATE TRIGGER IF NOT EXISTS trg_source_messages_quarantine_identity_insert
BEFORE INSERT ON source_messages
WHEN NEW.quarantine_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM email_quarantine q WHERE q.id=NEW.quarantine_id
      AND q.tenant=NEW.tenant AND q.mailbox=NEW.mailbox
      AND q.folder=NEW.folder AND q.graph_item_id=NEW.graph_item_id
)
BEGIN
    SELECT RAISE(ABORT, 'source/quarantine identity mismatch');
END;
CREATE TRIGGER IF NOT EXISTS trg_source_messages_quarantine_identity_update
BEFORE UPDATE OF quarantine_id, tenant, mailbox, folder, graph_item_id ON source_messages
WHEN NEW.quarantine_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM email_quarantine q WHERE q.id=NEW.quarantine_id
      AND q.tenant=NEW.tenant AND q.mailbox=NEW.mailbox
      AND q.folder=NEW.folder AND q.graph_item_id=NEW.graph_item_id
)
BEGIN
    SELECT RAISE(ABORT, 'source/quarantine identity mismatch');
END;
CREATE TABLE IF NOT EXISTS quarantine_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quarantine_id INTEGER NOT NULL REFERENCES email_quarantine(id) ON DELETE RESTRICT,
    actor_kind TEXT NOT NULL CHECK (actor_kind IN ('SYSTEM','ADMIN')),
    actor_email TEXT REFERENCES staff(email) ON DELETE RESTRICT,
    action TEXT NOT NULL CHECK (action IN ('CREATED','REVIEWED','REPROCESS_REQUESTED',
        'REPROCESS_SUCCEEDED','REPROCESS_FAILED','DISMISSED','RAW_EXPIRED')),
    occurred_at TEXT NOT NULL,
    reason_code TEXT NOT NULL CHECK (reason_code IN ('MIME_PARSE_FAILED',
        'RECOVERY_METADATA_INVALID','RECOVERY_VERSION_UNSUPPORTED','SOURCE_ITEM_UNAVAILABLE',
        'SOURCE_ITEM_FORBIDDEN','SOURCE_PAYLOAD_TOO_LARGE','RAW_QUOTA_EXCEEDED',
        'SOURCE_IDENTITY_INVALID','REPROCESSED','DISMISSED','CONTENT_UNAVAILABLE',
        'DUPLICATE_CONFIRMED','REVIEW_NOTE')),
    CHECK ((actor_kind='SYSTEM' AND actor_email IS NULL)
        OR (actor_kind='ADMIN' AND actor_email IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_quarantine_events_quarantine_time
    ON quarantine_events(quarantine_id, occurred_at, id);
CREATE TABLE IF NOT EXISTS task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    at TEXT NOT NULL,
    actor TEXT,
    action TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS admin_task_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email_id INTEGER NOT NULL REFERENCES emails(id) ON DELETE RESTRICT,
    item_key TEXT NOT NULL CHECK(length(item_key)=64),
    title TEXT NOT NULL CHECK(length(trim(title))>0),
    description TEXT NOT NULL DEFAULT '',
    priority TEXT NOT NULL CHECK(priority IN ('urgent','high','normal','low')),
    due_date TEXT,
    due_reason TEXT NOT NULL DEFAULT '',
    unresolved_reason TEXT NOT NULL CHECK(length(trim(unresolved_reason))>0),
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING','ASSIGNED','DISMISSED')),
    decision_reason TEXT,
    decided_by TEXT REFERENCES staff(email) ON DELETE RESTRICT,
    decided_at TEXT,
    task_id INTEGER REFERENCES tasks(id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL,
    UNIQUE(email_id,item_key),
    CHECK((status='PENDING' AND decision_reason IS NULL AND decided_by IS NULL AND decided_at IS NULL AND task_id IS NULL)
       OR (status='ASSIGNED' AND decision_reason IS NOT NULL AND decided_by IS NOT NULL AND decided_at IS NOT NULL AND task_id IS NOT NULL)
       OR (status='DISMISSED' AND decision_reason IS NOT NULL AND decided_by IS NOT NULL AND decided_at IS NOT NULL AND task_id IS NULL))
);
CREATE INDEX IF NOT EXISTS idx_admin_task_reviews_status ON admin_task_reviews(status,created_at,id);
CREATE TABLE IF NOT EXISTS admin_task_review_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id INTEGER NOT NULL REFERENCES admin_task_reviews(id) ON DELETE RESTRICT,
    action TEXT NOT NULL CHECK(action IN ('ASSIGNED','DISMISSED')),
    actor_email TEXT NOT NULL REFERENCES staff(email) ON DELETE RESTRICT,
    occurred_at TEXT NOT NULL,
    reason TEXT NOT NULL CHECK(length(trim(reason)) BETWEEN 1 AND 1000),
    task_id INTEGER REFERENCES tasks(id) ON DELETE RESTRICT,
    selected_assignee TEXT REFERENCES staff(email) ON DELETE RESTRICT,
    CHECK((action='ASSIGNED' AND selected_assignee IS NOT NULL)
       OR (action='DISMISSED' AND selected_assignee IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_admin_task_review_events_once ON admin_task_review_events(review_id);
CREATE TRIGGER IF NOT EXISTS trg_admin_task_review_events_no_update
BEFORE UPDATE ON admin_task_review_events BEGIN
    SELECT RAISE(ABORT, 'administrator review audit is immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_admin_task_review_events_no_delete
BEFORE DELETE ON admin_task_review_events BEGIN
    SELECT RAISE(ABORT, 'administrator review audit is immutable');
END;
CREATE TRIGGER IF NOT EXISTS trg_admin_task_review_events_assignee_required
BEFORE INSERT ON admin_task_review_events
WHEN (NEW.action='ASSIGNED' AND NEW.selected_assignee IS NULL)
  OR (NEW.action='DISMISSED' AND NEW.selected_assignee IS NOT NULL)
BEGIN
    SELECT RAISE(ABORT, 'invalid administrator review decision assignee');
END;
"""

_GRAPH_DELTA_CURSOR_MIGRATION = (
    """CREATE TABLE IF NOT EXISTS graph_delta_cursors (
        tenant_id TEXT NOT NULL CHECK (length(trim(tenant_id)) > 0),
        mailbox TEXT NOT NULL CHECK (length(trim(mailbox)) > 0),
        folder TEXT NOT NULL CHECK (length(trim(folder)) > 0),
        state_version INTEGER NOT NULL CHECK (state_version = 1),
        state_kind TEXT NOT NULL CHECK (state_kind IN ('INITIAL','NEXT','DELTA','RESYNC')),
        cursor_url TEXT NOT NULL CHECK (length(trim(cursor_url)) > 0),
        revision INTEGER NOT NULL DEFAULT 0
            CHECK (typeof(revision) = 'integer' AND revision >= 0),
        initial_cutoff_utc TEXT NOT NULL
            CHECK (strftime('%Y-%m-%dT%H:%M:%SZ', initial_cutoff_utc) IS NOT NULL
                AND strftime('%Y-%m-%dT%H:%M:%SZ', initial_cutoff_utc) = initial_cutoff_utc),
        active_cycle_cutoff_utc TEXT NOT NULL
            CHECK (strftime('%Y-%m-%dT%H:%M:%SZ', active_cycle_cutoff_utc) IS NOT NULL
                AND strftime('%Y-%m-%dT%H:%M:%SZ', active_cycle_cutoff_utc) = active_cycle_cutoff_utc),
        resync_generation INTEGER NOT NULL DEFAULT 0
            CHECK (typeof(resync_generation) = 'integer' AND resync_generation >= 0),
        created_at TEXT NOT NULL CHECK (length(trim(created_at)) > 0),
        updated_at TEXT NOT NULL CHECK (length(trim(updated_at)) > 0),
        PRIMARY KEY (tenant_id, mailbox, folder)
    )""",
    """CREATE TRIGGER IF NOT EXISTS trg_graph_delta_cursor_identity_immutable
        BEFORE UPDATE OF tenant_id, mailbox, folder, initial_cutoff_utc
        ON graph_delta_cursors
        WHEN NEW.tenant_id IS NOT OLD.tenant_id
          OR NEW.mailbox IS NOT OLD.mailbox
          OR NEW.folder IS NOT OLD.folder
          OR NEW.initial_cutoff_utc IS NOT OLD.initial_cutoff_utc
        BEGIN
            SELECT RAISE(ABORT, 'graph delta cursor identity and initial cutoff are immutable');
        END""",
    """CREATE TRIGGER IF NOT EXISTS trg_graph_delta_cursor_no_forward_cutoff
        BEFORE UPDATE OF active_cycle_cutoff_utc ON graph_delta_cursors
        WHEN NEW.active_cycle_cutoff_utc > OLD.active_cycle_cutoff_utc
        BEGIN
            SELECT RAISE(ABORT, 'graph delta active cutoff cannot advance');
        END""",
    """CREATE TRIGGER IF NOT EXISTS trg_graph_delta_cursor_generation_monotonic
        BEFORE UPDATE OF resync_generation ON graph_delta_cursors
        WHEN NEW.resync_generation < OLD.resync_generation
        BEGIN
            SELECT RAISE(ABORT, 'graph delta resync generation cannot decrease');
        END""",
    """CREATE TRIGGER IF NOT EXISTS trg_graph_delta_cursor_cutoff_order_insert
        BEFORE INSERT ON graph_delta_cursors
        WHEN NEW.active_cycle_cutoff_utc > NEW.initial_cutoff_utc
        BEGIN
            SELECT RAISE(ABORT, 'active graph delta cutoff exceeds initial cutoff');
        END""",
    """CREATE TRIGGER IF NOT EXISTS trg_graph_delta_cursor_cutoff_order_update
        BEFORE UPDATE OF initial_cutoff_utc, active_cycle_cutoff_utc ON graph_delta_cursors
        WHEN NEW.active_cycle_cutoff_utc > NEW.initial_cutoff_utc
        BEGIN
            SELECT RAISE(ABORT, 'active graph delta cutoff exceeds initial cutoff');
        END""",
    """CREATE TRIGGER IF NOT EXISTS trg_graph_delta_cursor_no_replacement_insert
        BEFORE INSERT ON graph_delta_cursors
        WHEN EXISTS (
            SELECT 1 FROM graph_delta_cursors
            WHERE tenant_id=NEW.tenant_id AND mailbox=NEW.mailbox AND folder=NEW.folder
        )
        BEGIN
            SELECT RAISE(ABORT, 'graph delta cursor already exists; replacement is prohibited');
        END""",
    """CREATE INDEX IF NOT EXISTS idx_graph_delta_cursors_state_updated
        ON graph_delta_cursors(state_kind, updated_at)""",
)

_LATER_COLUMNS = {
    "mail_cursors": [
        ("state_version", "INTEGER"),
        ("state_kind", "TEXT"),
        ("cursor_url", "TEXT"),
        ("revision", "INTEGER NOT NULL DEFAULT 0"),
    ],    "emails": [
        ('to_json', 'TEXT'),
        ('cc_json', 'TEXT'),
        ('delivered_to_json', 'TEXT'),
        ('attachments_json', 'TEXT'),
        ('is_automated', 'INTEGER'),
        ('recovery_version', 'INTEGER NOT NULL DEFAULT 0'),
        ('recovery_state', 'TEXT'),
        ('attempt_count', 'INTEGER NOT NULL DEFAULT 0'),
        ('last_attempt_at', 'TEXT'),
        ('next_retry_at', 'TEXT'),
        ('error_code', 'TEXT'),
    ],
    "staff": [("department", "TEXT"), ("aliases", "TEXT")],
    "tasks": [("needs_delegation", "INTEGER NOT NULL DEFAULT 0"), ("suggested_email", "TEXT"),
              ("delegated_by", "TEXT"), ("delegated_at", "TEXT"), ("allocation_note", "TEXT")],
}



def _require_active_transaction(connection: sqlite3.Connection) -> None:
    if not connection.in_transaction:
        raise SchemaIdentityError("Schema transformation requires a caller-owned transaction")
    try:
        enabled = connection.execute("PRAGMA foreign_keys").fetchone()[0]
    except sqlite3.Error:
        raise SchemaIdentityError("Schema transformation connection is invalid") from None
    if enabled != 1:
        raise SchemaIdentityError("Foreign-key enforcement must be enabled before migration")


def _execute_complete_statements(connection: sqlite3.Connection, script: str) -> None:
    """Execute complete SQL statements without executescript or transaction control."""
    _require_active_transaction(connection)
    pending = ""
    for line in script.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            statement = pending.strip()
            if statement:
                connection.execute(statement)
            pending = ""
    if pending.strip():
        raise sqlite3.OperationalError("incomplete schema statement")


def _apply_missing_profile_columns_in_transaction(
    connection: sqlite3.Connection,
) -> None:
    """Apply the recorded additive column changes to a recognized legacy profile."""
    _require_active_transaction(connection)
    for table, columns in _LATER_COLUMNS.items():
        quoted_table = '"' + table.replace('"', '""') + '"'
        existing = {
            row[1] for row in connection.execute(f"PRAGMA table_info({quoted_table})")
        }
        if not existing:
            continue
        for name, declaration in columns:
            if name not in existing:
                quoted_name = '"' + name.replace('"', '""') + '"'
                connection.execute(
                    f"ALTER TABLE {quoted_table} ADD COLUMN {quoted_name} {declaration}"
                )
                existing.add(name)


def _apply_graph_delta_schema_in_transaction(
    connection: sqlite3.Connection,
) -> None:
    """Install and validate the tenant cursor objects inside the caller transaction."""
    _require_active_transaction(connection)
    connection.execute(_GRAPH_DELTA_CURSOR_MIGRATION[0])
    invalid_cutoff = connection.execute(
        """SELECT 1 FROM graph_delta_cursors
           WHERE strftime('%Y-%m-%dT%H:%M:%SZ', initial_cutoff_utc) IS NULL
              OR strftime('%Y-%m-%dT%H:%M:%SZ', initial_cutoff_utc) != initial_cutoff_utc
              OR strftime('%Y-%m-%dT%H:%M:%SZ', active_cycle_cutoff_utc) IS NULL
              OR strftime('%Y-%m-%dT%H:%M:%SZ', active_cycle_cutoff_utc) != active_cycle_cutoff_utc
              OR active_cycle_cutoff_utc > initial_cutoff_utc
           LIMIT 1"""
    ).fetchone()
    if invalid_cutoff is not None:
        raise SchemaIdentityError("Existing tenant cursor cutoff data is invalid")
    for statement in _GRAPH_DELTA_CURSOR_MIGRATION[1:]:
        connection.execute(statement)


def _schema_objects(connection: sqlite3.Connection) -> dict[tuple[str, str], tuple[str, str | None]]:
    return {
        (row[0], row[1]): (row[2], row[3])
        for row in connection.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
        )
    }


def _current_schema_snapshot() -> tuple[
    dict[tuple[str, str], tuple[str, str | None]],
    dict[str, tuple[str, ...]],
]:
    """Read canonical objects and columns from an isolated memory schema."""
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN")
        _execute_complete_statements(connection, SCHEMA)
        _apply_graph_delta_schema_in_transaction(connection)
        objects = _schema_objects(connection)
        table_names = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )]
        columns = {}
        for table in table_names:
            quoted_table = '"' + table.replace('"', '""') + '"'
            columns[table] = tuple(
                row[1] for row in connection.execute(f"PRAGMA table_info({quoted_table})")
            )
        connection.rollback()
        return objects, columns
    except BaseException:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def _rebuild_legacy_mail_cursors_in_transaction(
    connection: sqlite3.Connection,
) -> None:
    """Rebuild only the evidenced legacy mail_cursors table, preserving its rows."""
    _require_active_transaction(connection)
    expected, current_columns = _current_schema_snapshot()
    actual = _schema_objects(connection)
    differences = {
        key for key in set(expected) | set(actual)
        if expected.get(key) != actual.get(key)
    }
    if not differences:
        return
    if differences != {("table", "mail_cursors")}:
        raise SchemaIdentityError("Legacy schema differs beyond the supported cursor table")

    table_names = [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )]
    for table in table_names:
        for foreign_key in connection.execute(
            'PRAGMA foreign_key_list("' + table.replace('"', '""') + '")'
        ):
            if foreign_key[2] == "mail_cursors":
                raise SchemaIdentityError("Legacy cursor table has foreign-key dependents")

    old_info = connection.execute('PRAGMA table_info("mail_cursors")').fetchall()
    old_columns = tuple(row[1] for row in old_info)
    target_sql = expected[("table", "mail_cursors")][1]
    target_info = current_columns.get("mail_cursors", ())
    if not target_sql or not old_columns or any(name not in target_info for name in old_columns):
        raise SchemaIdentityError("Legacy cursor columns cannot be preserved safely")

    triggers = [
        (name, sql) for (kind, name), (table, sql) in expected.items()
        if kind == "trigger" and table == "mail_cursors" and sql
    ]
    temporary_name = "__schema_migration_legacy_mail_cursors"
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name=?", (temporary_name,)
    ).fetchone() is not None:
        raise SchemaIdentityError("Legacy cursor rebuild staging object already exists")

    quote = lambda value: '"' + value.replace('"', '""') + '"'
    for name, _sql in triggers:
        connection.execute(f"DROP TRIGGER IF EXISTS {quote(name)}")
    connection.execute(
        f"ALTER TABLE mail_cursors RENAME TO {quote(temporary_name)}"
    )
    connection.execute(target_sql)
    kept_columns = tuple(name for name in target_info if name in old_columns)
    projection = ",".join(quote(name) for name in kept_columns)
    connection.execute(
        f"INSERT INTO mail_cursors ({projection}) "
        f"SELECT {projection} FROM {quote(temporary_name)}"
    )
    connection.execute(f"DROP TABLE {quote(temporary_name)}")
    for _name, sql in triggers:
        connection.execute(sql)


def _validate_current_schema_in_transaction(
    connection: sqlite3.Connection,
) -> None:
    _require_active_transaction(connection)
    if fingerprint_schema(connection) != CURRENT_SCHEMA_FINGERPRINT:
        raise SchemaIdentityError("Transformed schema does not match the supported current profile")
    integrity = [row[0] for row in connection.execute("PRAGMA integrity_check")]
    if integrity != ["ok"]:
        raise SchemaIdentityError("Transformed database failed SQLite integrity validation")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise SchemaIdentityError("Transformed database failed foreign-key validation")


def _set_current_markers_in_transaction(
    connection: sqlite3.Connection,
) -> SchemaIdentity:
    _require_active_transaction(connection)
    # Structural and data validation must precede both marker writes.
    _validate_current_schema_in_transaction(connection)
    connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    connection.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION}")
    return require_current_schema_identity(connection)


def _initialize_fresh_schema_in_transaction(
    connection: sqlite3.Connection,
) -> SchemaIdentity:
    """Initialize a genuinely empty database inside its caller-owned transaction."""
    _require_active_transaction(connection)
    if inspect_schema_identity(connection).kind is not SchemaIdentityKind.EMPTY:
        raise SchemaIdentityError("Fresh initialization requires a genuinely empty database")
    _execute_complete_statements(connection, SCHEMA)
    _apply_graph_delta_schema_in_transaction(connection)
    return _set_current_markers_in_transaction(connection)


def _migrate_v3_in_transaction(connection: sqlite3.Connection, expected_identity: SchemaIdentity) -> SchemaIdentity:
    """Apply only the additive review migration to the exact marked v3 schema."""
    _require_active_transaction(connection)
    if inspect_schema_identity(connection) != expected_identity or expected_identity.profile != "current-v3":
        raise SchemaIdentityError("v3 migration requires the exact inspected v3 schema")
    # The exact v3 fingerprint guarantees every prior object is canonical.
    # The exact v3 profile predates administrator review tables, so SCHEMA
    # creates the complete v4 tables including immutable assignee evidence.
    _execute_complete_statements(connection, SCHEMA)
    return _set_current_markers_in_transaction(connection)


def _migrate_legacy_in_transaction(
    connection: sqlite3.Connection,
    expected_identity: SchemaIdentity,
) -> SchemaIdentity:
    """Transform one exact archived historical profile in a caller transaction."""
    _require_active_transaction(connection)
    actual = inspect_schema_identity(connection)
    if actual != expected_identity:
        raise SchemaIdentityError("Historical database identity changed before migration")
    if actual.kind not in (
        SchemaIdentityKind.UNMARKED_LEGACY_CANDIDATE,
        SchemaIdentityKind.MARKED_HISTORICAL,
    ) or actual.profile not in ("legacy-core-v1", "legacy-ingestion-v1"):
        raise SchemaIdentityError("Historical database profile is not supported")
    _apply_missing_profile_columns_in_transaction(connection)
    _execute_complete_statements(connection, SCHEMA)
    _apply_graph_delta_schema_in_transaction(connection)
    _rebuild_legacy_mail_cursors_in_transaction(connection)
    return _set_current_markers_in_transaction(connection)


def _adopt_unmarked_current_in_transaction(
    connection: sqlite3.Connection,
    expected_identity: SchemaIdentity,
) -> SchemaIdentity:
    """Set markers on an exact current candidate without performing schema DDL."""
    _require_active_transaction(connection)
    actual = inspect_schema_identity(connection)
    if actual != expected_identity or actual.kind is not SchemaIdentityKind.UNMARKED_CURRENT_CANDIDATE:
        raise SchemaIdentityError("Current adoption requires the exact unmarked current schema")
    return _set_current_markers_in_transaction(connection)


def _apply_graph_delta_cursor_schema_in_transaction(
    connection: sqlite3.Connection,
) -> None:
    """Compatibility primitive for the tenant cursor DDL, with no transaction ownership."""
    _apply_graph_delta_schema_in_transaction(connection)
