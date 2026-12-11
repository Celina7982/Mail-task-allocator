"""SQLite storage."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from .schema_identity import (
    SchemaIdentityError,
    SchemaIdentityKind,
    inspect_schema_identity,
    require_current_schema_identity,
)
from .schema_migration import (
    SCHEMA,
    _GRAPH_DELTA_CURSOR_MIGRATION,
    _LATER_COLUMNS,
    _apply_graph_delta_cursor_schema_in_transaction,
    _execute_complete_statements,
    _initialize_fresh_schema_in_transaction,
)


def _initialize_empty_schema(conn: sqlite3.Connection) -> bool:
    """Create a fresh current schema and its identity markers atomically.

    Return False when another initializer completed while this connection was
    waiting for the write lock. The caller owns the connection, not this helper.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        # The first read may have raced with another process. Reclassify only
        # after owning SQLite's writer reservation.
        identity = inspect_schema_identity(conn)
        if identity.kind is SchemaIdentityKind.MARKED_CURRENT:
            require_current_schema_identity(conn)
            conn.rollback()
            return False
        if identity.kind is not SchemaIdentityKind.EMPTY:
            raise SchemaIdentityError("Database is no longer an empty fresh schema")

        _initialize_fresh_schema_in_transaction(conn)
        conn.commit()
        return True
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def connect(path: str, *, initialize: bool = True) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        # This setting is connection-local. Inspect persistent schema identity
        # before any journal-mode change, which would modify the database.
        conn.execute("PRAGMA foreign_keys = ON")
        identity = inspect_schema_identity(conn)

        if identity.kind is SchemaIdentityKind.EMPTY:
            if not initialize:
                # Preserve the non-initializing contract: an empty database can
                # be opened for explicit setup, without markers or WAL changes.
                return conn
            _initialize_empty_schema(conn)
            # The initializer rechecks under BEGIN IMMEDIATE. A concurrent
            # initializer may have won, so validate the committed result too.
            conn.execute("BEGIN")
            try:
                require_current_schema_identity(conn)
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
        elif identity.kind is SchemaIdentityKind.MARKED_CURRENT:
            # Validate a stable read snapshot. Never repair a marked database.
            conn.execute("BEGIN")
            try:
                require_current_schema_identity(conn)
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
        elif identity.kind is SchemaIdentityKind.MARKED_HISTORICAL:
            raise SchemaIdentityError(
                "Historical database requires an explicitly authorized migration"
            )
        else:
            raise SchemaIdentityError(
                "Database schema identity is unmarked, damaged, foreign, or unsupported"
            )

        # Only an initialized, structurally verified current database reaches
        # this persistent journal-mode change.
        if path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
        return conn
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        conn.close()
        raise





def _migrate_graph_delta_cursors(conn: sqlite3.Connection) -> None:
    """Transaction-owning compatibility wrapper for tenant cursor DDL."""
    if conn.in_transaction:
        raise sqlite3.ProgrammingError("Graph cursor wrapper requires an idle connection")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("BEGIN IMMEDIATE")
    try:
        _apply_graph_delta_cursor_schema_in_transaction(conn)
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def now() -> str:
    return datetime.now().replace(microsecond=0).isoformat(sep=" ")


def sync_staff(conn: sqlite3.Connection, staff) -> None:
    """Make the staff table mirror staff.yaml (people removed from the file become inactive)."""
    emails = [s.email for s in staff]
    with conn:
        for s in staff:
            conn.execute(
                """INSERT INTO staff(email, name, role, title, department, job_description, functions, aliases,
                   manager, active) VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(email) DO UPDATE SET name=excluded.name, role=excluded.role,
                   title=excluded.title, department=excluded.department,
                   job_description=excluded.job_description, functions=excluded.functions,
                   aliases=excluded.aliases, manager=excluded.manager, active=excluded.active""",
                (s.email, s.name, s.role, s.title, s.department, s.job_description, ",".join(s.functions),
                 ",".join(s.aliases), s.manager, int(s.active)),
            )
        placeholders = ",".join("?" * len(emails)) or "''"
        conn.execute(f"UPDATE staff SET active=0 WHERE email NOT IN ({placeholders})", emails)


def log_event(conn, task_id: int, action: str, detail: str = "", actor: str = "system") -> None:
    conn.execute("INSERT INTO task_events(task_id, at, actor, action, detail) VALUES (?,?,?,?,?)",
                 (task_id, now(), actor, action, detail))
