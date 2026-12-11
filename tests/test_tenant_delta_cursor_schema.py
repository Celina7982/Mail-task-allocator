"""Offline enforcement tests for the additive tenant delta cursor schema."""
from __future__ import annotations

import sqlite3
from contextlib import closing
import importlib.machinery
import importlib.util
from pathlib import Path

import pytest

from mailtracker import restore
from mailtracker.db import SCHEMA, _migrate_graph_delta_cursors, connect
from mailtracker.schema_identity import inspect_schema_identity


STAMP = "2026-05-06T07:08:09Z"
URL = "https://graph.microsoft.com/v1.0/users/shared@example.test/mailFolders/inbox/messages/delta"
VALID_STATES = ("INITIAL", "NEXT", "DELTA", "RESYNC")
CHECKED_DATABASES: list[str] = []
ROOT = Path(__file__).resolve().parents[1]
LEGACY_INGESTION_DB = ROOT / "audit-backups" / "610C-4D-4D-2B-1" / "db.py.pre-tenant-delta-cursors.bak"


def _legacy_ingestion_module():
    loader = importlib.machinery.SourceFileLoader("legacy_ingestion_schema_for_cursor_tests", str(LEGACY_INGESTION_DB))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _row(tenant="tenant-a", mailbox="shared@example.test", folder="inbox", **changes):
    row = {
        "tenant_id": tenant,
        "mailbox": mailbox,
        "folder": folder,
        "state_version": 1,
        "state_kind": "INITIAL",
        "cursor_url": URL,
        "revision": 0,
        "initial_cutoff_utc": STAMP,
        "active_cycle_cutoff_utc": STAMP,
        "resync_generation": 0,
        "created_at": STAMP,
        "updated_at": STAMP,
    }
    row.update(changes)
    return row


def _insert(conn, **changes):
    row = _row(**changes)
    columns = tuple(row)
    conn.execute(
        f"INSERT INTO graph_delta_cursors ({','.join(columns)}) "
        f"VALUES ({','.join('?' for _ in columns)})",
        tuple(row[column] for column in columns),
    )


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "cursor-schema.sqlite3"
    conn = connect(str(path))
    tracked = [path]
    try:
        yield conn, path, tracked
    finally:
        conn.close()
        for db_path in tracked:
            check = sqlite3.connect(str(db_path))
            try:
                integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
                foreign_keys = check.execute("PRAGMA foreign_key_check").fetchall()
                print(f"INTEGRITY_CHECKED path={db_path} integrity={integrity} fk_violations={len(foreign_keys)}")
                assert integrity == "ok"
                assert foreign_keys == []
                CHECKED_DATABASES.append(str(db_path))
            finally:
                check.close()


def _fresh_legacy_database(path):
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO mail_cursors(mailbox,folder,last_seen) VALUES(?,?,?)",
            ("historic@example.test", "inbox", "legacy-boundary"),
        )
        conn.execute(
            "INSERT INTO emails(message_id,subject) VALUES(?,?)",
            ("<historic@example.test>", "preserve me"),
        )
        conn.commit()
    finally:
        conn.close()


def test_fresh_creation_has_expected_columns_constraints_triggers_and_index(database):
    conn, _, _ = database
    columns = {row["name"]: row for row in conn.execute("PRAGMA table_info(graph_delta_cursors)")}
    assert set(columns) == {
        "tenant_id", "mailbox", "folder", "state_version", "state_kind", "cursor_url",
        "revision", "initial_cutoff_utc", "active_cycle_cutoff_utc", "resync_generation",
        "created_at", "updated_at",
    }
    assert [columns[name]["pk"] for name in ("tenant_id", "mailbox", "folder")] == [1, 2, 3]
    assert columns["revision"]["dflt_value"] == "0"
    assert columns["resync_generation"]["dflt_value"] == "0"
    objects = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert {
        "trg_graph_delta_cursor_identity_immutable",
        "trg_graph_delta_cursor_no_forward_cutoff",
        "trg_graph_delta_cursor_generation_monotonic",
        "idx_graph_delta_cursors_state_updated",
    } <= objects
    _insert(conn)
    conn.commit()


def test_legacy_migration_preserves_exact_rows_and_repeated_initialization(tmp_path, database):
    _, _, tracked = database
    source = tmp_path / "pre-tenant-source.sqlite3"
    path = tmp_path / "pre-tenant-migration.sqlite3"
    legacy = _legacy_ingestion_module().connect(str(source))
    try:
        legacy.execute(
            "INSERT INTO mail_cursors(mailbox,folder,last_seen) VALUES(?,?,?)",
            ("historic@example.test", "inbox", "legacy-boundary"),
        )
        legacy.execute(
            "INSERT INTO emails(message_id,subject,recovery_version,recovery_state) VALUES(?,?,?,?)",
            ("<historic@example.test>", "preserve me", 1, "PENDING"),
        )
        legacy.commit()
    finally:
        legacy.close()
    with closing(sqlite3.connect(source)) as source_connection, closing(
        sqlite3.connect(path)
    ) as staging_connection:
        source_connection.backup(staging_connection)
        staging_connection.execute("PRAGMA journal_mode=DELETE")
    with closing(sqlite3.connect(path)) as connection:
        expected_identity = inspect_schema_identity(connection)
    tracked.append(path)
    restore._migrate_legacy_staging(path, expected_identity)
    conn = connect(str(path))
    try:
        assert tuple(conn.execute(
            "SELECT mailbox,folder,last_seen,state_version,state_kind,cursor_url,revision "
            "FROM mail_cursors"
        ).fetchone()) == ("historic@example.test", "inbox", "legacy-boundary", None, None, None, 0)
        assert tuple(conn.execute("SELECT message_id,subject FROM emails").fetchone()) == (
            "<historic@example.test>", "preserve me"
        )
        assert tuple(conn.execute("SELECT recovery_version,recovery_state FROM emails").fetchone()) == (1, "PENDING")
        assert conn.execute("SELECT count(*) FROM graph_delta_cursors").fetchone()[0] == 0
    finally:
        conn.close()
    again = connect(str(path))
    try:
        assert tuple(again.execute("SELECT mailbox,folder,last_seen FROM mail_cursors").fetchone()) == (
            "historic@example.test", "inbox", "legacy-boundary"
        )
        assert tuple(again.execute("SELECT message_id,subject FROM emails").fetchone()) == (
            "<historic@example.test>", "preserve me"
        )
    finally:
        again.close()


def test_tenant_isolation_and_composite_key_uniqueness(database):
    conn, _, _ = database
    _insert(conn, tenant="tenant-a")
    _insert(conn, tenant="tenant-b")
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, tenant="tenant-a")
    assert conn.execute("SELECT count(*) FROM graph_delta_cursors").fetchone()[0] == 2
    conn.execute(
        "UPDATE graph_delta_cursors SET revision=revision+1 WHERE tenant_id='tenant-a'"
    )
    assert conn.execute(
        "SELECT revision FROM graph_delta_cursors WHERE tenant_id='tenant-a'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT revision FROM graph_delta_cursors WHERE tenant_id='tenant-b'"
    ).fetchone()[0] == 0


@pytest.mark.parametrize("field,value", [
    ("tenant_id", None), ("tenant_id", ""), ("tenant_id", "   "),
    ("mailbox", None), ("mailbox", ""), ("mailbox", " "),
    ("folder", None), ("folder", ""), ("folder", "  "),
])
def test_identity_fields_reject_null_and_empty(database, field, value):
    conn, _, _ = database
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, **{field: value})


@pytest.mark.parametrize("field,value", [
    ("state_version", None), ("state_version", 0), ("state_version", 2),
    ("state_kind", None), ("state_kind", "BROKEN"),
])
def test_version_and_state_checks_reject_unsupported_values(database, field, value):
    conn, _, _ = database
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, **{field: value})


@pytest.mark.parametrize("state", VALID_STATES)
def test_each_state_requires_a_nonempty_cursor_url(database, state):
    conn, _, _ = database
    _insert(conn, tenant=f"accepted-{state}", state_kind=state, cursor_url=URL)
    for value in (None, ""):
        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, tenant=f"rejected-{state}-{value}", state_kind=state, cursor_url=value)


@pytest.mark.parametrize("field,value", [
    ("revision", -1), ("revision", 1.5), ("revision", "not-an-integer"),
    ("resync_generation", -1), ("resync_generation", 1.5),
    ("resync_generation", "not-an-integer"),
])
def test_revision_and_generation_reject_negative_and_noninteger_values(database, field, value):
    conn, _, _ = database
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, **{field: value})


@pytest.mark.parametrize("field,value", [
    ("initial_cutoff_utc", "2026-02-30T00:00:00Z"),
    ("initial_cutoff_utc", "2026-01-01 00:00:00Z"),
    ("initial_cutoff_utc", "not-a-date"),
    ("active_cycle_cutoff_utc", "2026-04-31T00:00:00Z"),
    ("active_cycle_cutoff_utc", "2026-01-01T00:00:00+00:00"),
    ("active_cycle_cutoff_utc", ""),
    ("active_cycle_cutoff_utc", None),
])
def test_cutoffs_require_canonical_real_utc_timestamps(database, field, value):
    conn, _, _ = database
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, **{field: value})


@pytest.mark.parametrize("field", ["created_at", "updated_at"])
@pytest.mark.parametrize("value", [None, ""])
def test_required_timestamps_reject_null_and_empty(database, field, value):
    conn, _, _ = database
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, **{field: value})


@pytest.mark.parametrize("field,value", [
    ("tenant_id", "tenant-b"), ("mailbox", "other@example.test"), ("folder", "sentitems"),
    ("initial_cutoff_utc", "2026-05-05T07:08:09Z"),
])
def test_cursor_identity_and_initial_cutoff_are_immutable(database, field, value):
    conn, _, _ = database
    _insert(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(f"UPDATE graph_delta_cursors SET {field}=?", (value,))


def test_forward_active_cutoff_and_generation_decrease_are_rejected(database):
    conn, _, _ = database
    _insert(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE graph_delta_cursors SET active_cycle_cutoff_utc='2026-05-07T07:08:09Z'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE graph_delta_cursors SET resync_generation=-1")
    conn.execute("UPDATE graph_delta_cursors SET active_cycle_cutoff_utc='2026-05-05T07:08:09Z', resync_generation=1")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE graph_delta_cursors SET resync_generation=0")


def test_active_cutoff_cannot_exceed_initial_cutoff_on_insert_or_update(database):
    conn, _, _ = database
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, active_cycle_cutoff_utc="2026-05-07T07:08:09Z")
    _insert(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE graph_delta_cursors SET active_cycle_cutoff_utc='2026-05-07T07:08:09Z'")


@pytest.mark.parametrize("mode", ["conflict_update_initial", "conflict_update_active", "replace"])
def test_cutoff_protection_cannot_be_bypassed_by_upsert(database, mode):
    conn, _, _ = database
    _insert(conn)
    if mode == "conflict_update_initial":
        sql = "INSERT INTO graph_delta_cursors VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(tenant_id,mailbox,folder) DO UPDATE SET initial_cutoff_utc=excluded.initial_cutoff_utc"
        row = _row(initial_cutoff_utc="2026-05-05T07:08:09Z")
    elif mode == "conflict_update_active":
        sql = "INSERT INTO graph_delta_cursors VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(tenant_id,mailbox,folder) DO UPDATE SET active_cycle_cutoff_utc=excluded.active_cycle_cutoff_utc"
        row = _row(active_cycle_cutoff_utc="2026-05-07T07:08:09Z")
    else:
        sql = "INSERT OR REPLACE INTO graph_delta_cursors VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
        row = _row(initial_cutoff_utc="2026-05-05T07:08:09Z", active_cycle_cutoff_utc="2026-05-05T07:08:09Z")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, tuple(row.values()))
    assert conn.execute("SELECT initial_cutoff_utc FROM graph_delta_cursors").fetchone()[0] == STAMP


def test_legacy_mail_cursor_remains_unchanged(database):
    conn, _, _ = database
    conn.execute(
        "INSERT INTO mail_cursors(mailbox,folder,last_seen) VALUES(?,?,?)",
        ("legacy@example.test", "inbox", "legacy-last-seen"),
    )
    _insert(conn)
    assert tuple(conn.execute(
        "SELECT mailbox,folder,last_seen,state_version,state_kind,cursor_url,revision FROM mail_cursors"
    ).fetchone()) == ("legacy@example.test", "inbox", "legacy-last-seen", None, None, None, 0)


def test_interrupted_migration_rolls_back_all_ddl_preserves_rows_and_retries(tmp_path, database):
    _, _, tracked = database
    path = tmp_path / "migration-interruption.sqlite3"
    tracked.append(path)
    _fresh_legacy_database(path)
    conn = sqlite3.connect(str(path))
    try:
        transaction_events = []
        conn.set_authorizer(
            lambda action, a1, a2, db_name, source: (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_CREATE_INDEX and a1 == "idx_graph_delta_cursors_state_updated"
                else (transaction_events.append((action, a1)) or sqlite3.SQLITE_OK)
            )
        )
        with pytest.raises(sqlite3.DatabaseError):
            _migrate_graph_delta_cursors(conn)
        conn.set_authorizer(None)
        assert not conn.in_transaction
        objects = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'graph_delta_cursor%' "
            "OR name='graph_delta_cursors'"
        )}
        assert objects == set()
        assert tuple(conn.execute("SELECT mailbox,folder,last_seen FROM mail_cursors").fetchone()) == (
            "historic@example.test", "inbox", "legacy-boundary"
        )
        assert tuple(conn.execute("SELECT message_id,subject FROM emails").fetchone()) == (
            "<historic@example.test>", "preserve me"
        )
        conn.set_authorizer(None)
        _migrate_graph_delta_cursors(conn)
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE name='graph_delta_cursors'"
        ).fetchone()[0] == 1
        conn.commit()
        _migrate_graph_delta_cursors(conn)
        assert conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE name='graph_delta_cursors'"
        ).fetchone()[0] == 1
    finally:
        conn.set_authorizer(None)
        conn.close()


def test_migration_uses_one_explicit_transaction_without_implicit_commits(tmp_path, database):
    _, _, tracked = database
    path = tmp_path / "migration-transaction.sqlite3"
    tracked.append(path)
    conn = sqlite3.connect(str(path))
    events = []
    try:
        conn.set_authorizer(
            lambda action, a1, a2, db_name, source: (
                events.append(a1) if action == sqlite3.SQLITE_TRANSACTION else None
            ) or sqlite3.SQLITE_OK
        )
        _migrate_graph_delta_cursors(conn)
        assert events == ["BEGIN", "COMMIT"]
        assert not conn.in_transaction
    finally:
        conn.set_authorizer(None)
        conn.close()
