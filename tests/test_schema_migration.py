"""Offline tests for caller-transaction schema migration primitives."""
from __future__ import annotations

from contextlib import closing
import hashlib
import importlib.machinery
import importlib.util
from pathlib import Path
import sqlite3
from dataclasses import replace

import pytest

from mailtracker import db, restore, schema_migration
from mailtracker import migration_authorization as migration_auth
from mailtracker.schema_identity import (
    APPLICATION_ID,
    CURRENT_SCHEMA_VERSION,
    CURRENT_SCHEMA_FINGERPRINT,
    SchemaIdentityError,
    SchemaIdentityKind,
    inspect_schema_identity,
)


ROOT = Path(__file__).resolve().parents[1]
ARCHIVES = {
    "legacy-core-v1": ROOT / "audit-backups/610C-4D-4B-1/db.py.pre-schema-foundations.bak",
    "legacy-ingestion-v1": ROOT / "audit-backups/610C-4D-4D-2B-1/db.py.pre-tenant-delta-cursors.bak",
}
STAMP = "2026-12-01T10:00:00Z"


@pytest.fixture(autouse=True)
def check_fixture_database_integrity(tmp_path):
    yield
    for path in tmp_path.rglob("*.db"):
        with closing(sqlite3.connect(path)) as connection:
            assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


class InjectedFailure(BaseException):
    pass


def _legacy_module(profile):
    archive = ARCHIVES[profile]
    loader = importlib.machinery.SourceFileLoader(f"archived_{profile}", str(archive))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _table_columns(connection, table):
    return {row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')}


def _seed_profile(connection):
    connection.execute(
        "INSERT INTO staff(email,name,role) VALUES(?,?,?)",
        ("operator@example.test", "Synthetic Operator", "admin"),
    )
    connection.execute(
        "INSERT INTO users(email,password_hash) VALUES(?,?)",
        ("operator@example.test", "synthetic-hash"),
    )
    email_columns = _table_columns(connection, "emails")
    email_values = {
        "message_id": "<migration@example.test>",
        "subject": "Preserve this row",
        "body": "Synthetic body",
        "recovery_version": 1,
        "recovery_state": "PENDING",
        "attempt_count": 2,
        "error_code": "AI_BUSY",
    }
    selected = [(name, value) for name, value in email_values.items() if name in email_columns]
    connection.execute(
        f"INSERT INTO emails({','.join(name for name, _ in selected)}) "
        f"VALUES({','.join('?' for _ in selected)})",
        tuple(value for _, value in selected),
    )
    email_id = connection.execute(
        "SELECT id FROM emails WHERE message_id=?", ("<migration@example.test>",)
    ).fetchone()[0]
    task_id = connection.execute(
        "INSERT INTO tasks(staff_email,email_id,title,created_at,due_date) VALUES(?,?,?,?,?)",
        ("operator@example.test", email_id, "Synthetic task", STAMP, "2026-12-03"),
    ).lastrowid
    if "task_events" in {
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }:
        connection.execute(
            "INSERT INTO task_events(task_id,at,actor,action,detail) VALUES(?,?,?,?,?)",
            (task_id, STAMP, "operator@example.test", "created", "synthetic audit"),
        )
    if "email_processing_reservations" in {
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }:
        connection.execute(
            "INSERT INTO email_processing_reservations"
            "(email_id,reservation_token,reserved_at,expires_at) VALUES(?,?,?,?)",
            (email_id, "synthetic-reservation", STAMP, "2026-12-01T10:10:00Z"),
        )
    cursor_values = {"mailbox": "operator@example.test", "folder": "inbox", "last_seen": "legacy-cursor"}
    cursor_columns = _table_columns(connection, "mail_cursors")
    cursor_values = {name: value for name, value in cursor_values.items() if name in cursor_columns}
    connection.execute(
        f"INSERT INTO mail_cursors({','.join(cursor_values)}) "
        f"VALUES({','.join('?' for _ in cursor_values)})",
        tuple(cursor_values.values()),
    )

    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "email_quarantine" in tables:
        quarantine_id = connection.execute(
            "INSERT INTO email_quarantine(tenant,mailbox,folder,graph_item_id,error_code,first_seen_at,last_seen_at) "
            "VALUES(?,?,?,?,?,?,?)",
            ("tenant-fixture", "operator@example.test", "inbox", "item-1", "MIME_PARSE_FAILED", STAMP, STAMP),
        ).lastrowid
        connection.execute(
            "INSERT INTO quarantine_events(quarantine_id,actor_kind,action,occurred_at,reason_code) "
            "VALUES(?, 'SYSTEM','CREATED',?,'MIME_PARSE_FAILED')",
            (quarantine_id, STAMP),
        )
        if "source_messages" in tables:
            connection.execute(
                "INSERT INTO source_messages(tenant,mailbox,folder,graph_item_id,email_id,status,observed_at,updated_at) "
                "VALUES(?,?,?,?,?,'STORED',?,?)",
                ("tenant-fixture", "operator@example.test", "inbox", "item-1", email_id, STAMP, STAMP),
            )
    connection.commit()


def _make_legacy_stage(tmp_path, profile="legacy-ingestion-v1", *, marked=False):
    source = tmp_path / f"{profile}-source-{int(marked)}.db"
    staging = tmp_path / f"{profile}-stage-{int(marked)}.db"
    source_connection = _legacy_module(profile).connect(str(source))
    try:
        _seed_profile(source_connection)
    finally:
        source_connection.close()
    with closing(sqlite3.connect(source)) as source_connection, closing(
        sqlite3.connect(staging)
    ) as staging_connection:
        source_connection.backup(staging_connection)
        staging_connection.execute("PRAGMA journal_mode=DELETE")
    if marked:
        version = 1 if profile == "legacy-core-v1" else 2
        with closing(sqlite3.connect(staging)) as connection:
            connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
            connection.execute(f"PRAGMA user_version={version}")
    with closing(sqlite3.connect(staging)) as connection:
        identity = inspect_schema_identity(connection)
    return source, staging, identity


def _row_snapshot(path, preserve_columns=None):
    return restore._existing_row_fingerprints(path, preserve_columns)


def _assert_current(path):
    with closing(sqlite3.connect(path)) as connection:
        identity = inspect_schema_identity(connection)
        assert identity.kind is SchemaIdentityKind.MARKED_CURRENT
        assert identity.fingerprint == CURRENT_SCHEMA_FINGERPRINT
        assert connection.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
        assert connection.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert [row[0] for row in connection.execute("PRAGMA integrity_check")] == ["ok"]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("profile", tuple(ARCHIVES))
@pytest.mark.parametrize("marked", (False, True), ids=("unmarked", "marked-historical"))
def test_archived_profiles_migrate_on_staging_copy_in_one_transaction(
    tmp_path, monkeypatch, profile, marked
):
    source, staging, expected = _make_legacy_stage(tmp_path, profile, marked=marked)
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    source_rows = _row_snapshot(source)
    original_columns = {table: value[0] for table, value in source_rows.items()}
    events = []
    original_connect = sqlite3.connect

    def traced_connect(database, *args, **kwargs):
        connection = original_connect(database, *args, **kwargs)
        if str(database) == str(staging):
            connection.set_authorizer(
                lambda action, first, second, db_name, trigger: (
                    events.append(first) if action == sqlite3.SQLITE_TRANSACTION else None
                ) or sqlite3.SQLITE_OK
            )
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    restore._migrate_legacy_staging(staging, expected)
    assert events == ["BEGIN", "COMMIT"]
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash
    _assert_current(staging)
    assert restore._same_preserved_rows(
        source_rows, _row_snapshot(staging, original_columns)
    )
    with closing(sqlite3.connect(staging)) as connection:
        assert connection.execute("SELECT last_seen FROM mail_cursors").fetchall() == [("legacy-cursor",)]
        assert connection.execute("SELECT recovery_state FROM emails").fetchall() == [("PENDING",)]
        assert connection.execute("SELECT count(*) FROM email_processing_reservations").fetchone()[0] == 1
        if profile == "legacy-ingestion-v1":
            assert connection.execute("SELECT count(*) FROM email_quarantine").fetchone()[0] == 1
            assert connection.execute("SELECT count(*) FROM quarantine_events").fetchone()[0] == 1
            assert connection.execute("SELECT count(*) FROM source_messages").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM graph_delta_cursors").fetchone()[0] == 0


@pytest.mark.parametrize("failure_point", ("columns", "cursor-rebuild", "tenant-ddl", "markers"))
def test_migration_failure_rolls_back_complete_staging_transaction(
    tmp_path, monkeypatch, failure_point
):
    source, staging, expected = _make_legacy_stage(tmp_path, "legacy-core-v1")
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    original_identity = expected
    original_rows = _row_snapshot(staging)
    if failure_point == "columns":
        name = "_apply_missing_profile_columns_in_transaction"
    elif failure_point == "cursor-rebuild":
        name = "_rebuild_legacy_mail_cursors_in_transaction"
    elif failure_point == "tenant-ddl":
        name = "_apply_graph_delta_schema_in_transaction"
    else:
        name = "_set_current_markers_in_transaction"
    original = getattr(schema_migration, name)

    def fail_after(connection, *args):
        result = original(connection, *args)
        raise InjectedFailure(failure_point)

    monkeypatch.setattr(schema_migration, name, fail_after)
    with pytest.raises(InjectedFailure):
        restore._migrate_legacy_staging(staging, expected)
    monkeypatch.setattr(schema_migration, name, original)
    with closing(sqlite3.connect(staging)) as connection:
        assert inspect_schema_identity(connection) == original_identity
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert _row_snapshot(staging) == original_rows

    restore._migrate_legacy_staging(staging, expected)
    _assert_current(staging)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash


def test_migration_primitive_requires_caller_transaction_and_never_commits(tmp_path):
    _, staging, expected = _make_legacy_stage(tmp_path, "legacy-ingestion-v1")
    before = hashlib.sha256(staging.read_bytes()).hexdigest()
    idle = sqlite3.connect(staging)
    idle.execute("PRAGMA foreign_keys=ON")
    try:
        with pytest.raises(SchemaIdentityError):
            schema_migration._migrate_legacy_in_transaction(idle, expected)
        assert not idle.in_transaction
    finally:
        idle.close()

    connection = sqlite3.connect(staging)
    connection.execute("PRAGMA foreign_keys=ON")
    events = []
    connection.set_authorizer(
        lambda action, first, second, db_name, trigger: (
            events.append(first) if action == sqlite3.SQLITE_TRANSACTION else None
        ) or sqlite3.SQLITE_OK
    )
    try:
        connection.execute("BEGIN IMMEDIATE")
        events.clear()
        identity = schema_migration._migrate_legacy_in_transaction(connection, expected)
        assert identity.kind is SchemaIdentityKind.MARKED_CURRENT
        assert connection.in_transaction
        assert events == []
        connection.rollback()
    finally:
        connection.set_authorizer(None)
        connection.close()
    assert hashlib.sha256(staging.read_bytes()).hexdigest() == before
    with closing(sqlite3.connect(staging)) as check:
        assert inspect_schema_identity(check) == expected


def test_unmarked_current_adoption_is_transactional_and_performs_no_ddl(tmp_path):
    marked = tmp_path / "marked-current.db"
    connection = db.connect(str(marked))
    try:
        connection.execute("INSERT INTO emails(message_id,subject) VALUES(?,?)", ("adopt@example.test", "keep"))
        connection.commit()
    finally:
        connection.close()
    staging = tmp_path / "unmarked-current.db"
    with closing(sqlite3.connect(marked)) as source, closing(sqlite3.connect(staging)) as destination:
        source.backup(destination)
        destination.execute("PRAGMA journal_mode=DELETE")
        destination.execute("PRAGMA application_id=0")
        destination.execute("PRAGMA user_version=0")
    with closing(sqlite3.connect(staging)) as connection:
        expected = inspect_schema_identity(connection)
        before_objects = schema_migration._schema_objects(connection)
    assert expected.kind is SchemaIdentityKind.UNMARKED_CURRENT_CANDIDATE

    connection = sqlite3.connect(staging)
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        connection.execute("BEGIN IMMEDIATE")
        identity = schema_migration._adopt_unmarked_current_in_transaction(connection, expected)
        assert identity.kind is SchemaIdentityKind.MARKED_CURRENT
        assert schema_migration._schema_objects(connection) == before_objects
        connection.rollback()
    finally:
        connection.close()
    with closing(sqlite3.connect(staging)) as connection:
        assert inspect_schema_identity(connection).kind is SchemaIdentityKind.UNMARKED_CURRENT_CANDIDATE

    connection = sqlite3.connect(staging)
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        connection.execute("BEGIN IMMEDIATE")
        schema_migration._adopt_unmarked_current_in_transaction(connection, expected)
        connection.commit()
    finally:
        connection.close()
    _assert_current(staging)
    with closing(sqlite3.connect(staging)) as connection:
        assert connection.execute("SELECT subject FROM emails WHERE message_id='adopt@example.test'").fetchone()[0] == "keep"


def test_damaged_historical_schema_is_rejected_without_repair(tmp_path):
    _, staging, expected = _make_legacy_stage(tmp_path, "legacy-ingestion-v1")
    with closing(sqlite3.connect(staging)) as connection:
        connection.execute("CREATE TABLE unexpected(value TEXT)")
    before = hashlib.sha256(staging.read_bytes()).hexdigest()
    connection = sqlite3.connect(staging)
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(SchemaIdentityError):
            schema_migration._migrate_legacy_in_transaction(connection, expected)
        connection.rollback()
    finally:
        connection.close()
    assert hashlib.sha256(staging.read_bytes()).hexdigest() == before
    with closing(sqlite3.connect(staging)) as connection:
        assert connection.execute("SELECT 1 FROM sqlite_master WHERE name='unexpected'").fetchone() is not None
        assert inspect_schema_identity(connection).kind is SchemaIdentityKind.DAMAGED_OR_MISMATCHED


def test_fresh_schema_primitive_requires_transaction_and_rolls_back(tmp_path, monkeypatch):
    path = tmp_path / "fresh-rollback.db"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    with pytest.raises(SchemaIdentityError):
        schema_migration._initialize_fresh_schema_in_transaction(connection)
    connection.execute("BEGIN IMMEDIATE")
    original = schema_migration._execute_complete_statements

    def injected(conn, script):
        original(conn, script.split(";", 1)[0] + ";")
        raise InjectedFailure("fresh-ddl")

    monkeypatch.setattr(schema_migration, "_execute_complete_statements", injected)
    try:
        with pytest.raises(InjectedFailure):
            schema_migration._initialize_fresh_schema_in_transaction(connection)
        connection.rollback()
    finally:
        connection.close()
        monkeypatch.setattr(schema_migration, "_execute_complete_statements", original)
    with closing(sqlite3.connect(path)) as check:
        assert inspect_schema_identity(check).kind is SchemaIdentityKind.EMPTY
        assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert check.execute("PRAGMA foreign_key_check").fetchall() == []
    initialized = db.connect(str(path))
    initialized.close()
    _assert_current(path)


def test_exact_v3_review_migration_preserves_rows_and_graph_cursor(tmp_path):
    path = tmp_path / "v3-current.db"
    connection = db.connect(str(path))
    with connection:
        connection.execute("INSERT INTO emails(message_id,subject) VALUES('v3@example.test','Keep')")
        connection.execute("""INSERT INTO graph_delta_cursors(tenant_id,mailbox,folder,state_version,state_kind,
            cursor_url,revision,initial_cutoff_utc,active_cycle_cutoff_utc,created_at,updated_at)
            VALUES('tenant','mailbox','inbox',1,'DELTA','https://graph.invalid/delta',3,
            '2026-12-01T10:00:00Z','2026-12-01T09:00:00Z','now','now')""")
        connection.execute("DROP TABLE admin_task_review_events")
        connection.execute("DROP TABLE admin_task_reviews")
        connection.execute("PRAGMA application_id = 1096174924")
        connection.execute("PRAGMA user_version = 3")
    expected = inspect_schema_identity(connection)
    assert expected.kind is SchemaIdentityKind.MARKED_HISTORICAL
    assert expected.profile == "current-v3"
    connection.execute("BEGIN IMMEDIATE")
    schema_migration._migrate_v3_in_transaction(connection, expected)
    connection.commit()
    assert inspect_schema_identity(connection).kind is SchemaIdentityKind.MARKED_CURRENT
    assert connection.execute("SELECT subject FROM emails").fetchone()[0] == "Keep"
    assert tuple(connection.execute("SELECT revision,cursor_url FROM graph_delta_cursors").fetchone()) == (3, "https://graph.invalid/delta")
    assert connection.execute("SELECT count(*) FROM admin_task_reviews").fetchone()[0] == 0
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    connection.close()


def test_v3_review_migration_failure_rolls_back(tmp_path, monkeypatch):
    path = tmp_path / "v3-rollback.db"
    connection = db.connect(str(path))
    with connection:
        connection.execute("DROP TABLE admin_task_review_events")
        connection.execute("DROP TABLE admin_task_reviews")
        connection.execute("PRAGMA application_id = 1096174924")
        connection.execute("PRAGMA user_version = 3")
    expected = inspect_schema_identity(connection)
    original = schema_migration._execute_complete_statements
    def fail_after_schema(conn, script):
        original(conn, script)
        raise RuntimeError("injected migration failure")
    monkeypatch.setattr(schema_migration, "_execute_complete_statements", fail_after_schema)
    connection.execute("BEGIN IMMEDIATE")
    with pytest.raises(RuntimeError, match="injected"):
        schema_migration._migrate_v3_in_transaction(connection, expected)
    connection.rollback()
    monkeypatch.setattr(schema_migration, "_execute_complete_statements", original)
    assert inspect_schema_identity(connection).profile == "current-v3"
    assert connection.execute("SELECT 1 FROM sqlite_master WHERE name='admin_task_reviews'").fetchone() is None
    connection.close()


def test_authorized_v3_staging_migration_preserves_data_and_rejects_mismatch(tmp_path, monkeypatch):
    path = tmp_path / "authorized-v3-stage.db"
    connection = db.connect(str(path))
    with connection:
        connection.execute("INSERT INTO emails(message_id,subject) VALUES('approved-v3@example.test','Preserve')")
        connection.execute("INSERT INTO graph_delta_cursors(tenant_id,mailbox,folder,state_version,state_kind,"
            "cursor_url,revision,initial_cutoff_utc,active_cycle_cutoff_utc,created_at,updated_at) "
            "VALUES('00000000-0000-0000-0000-000000000001','shared@example.test','inbox',1,'INITIAL',"
            "'https://graph.microsoft.com/v1.0/users/shared@example.test/mailFolders/inbox/messages/delta',7,"
            "'2026-12-01T10:00:00Z','2026-12-01T09:00:00Z','now','now')")
        connection.execute("DROP TABLE admin_task_review_events")
        connection.execute("DROP TABLE admin_task_reviews")
        connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
        connection.execute("PRAGMA user_version=3")
    connection.close()
    with closing(sqlite3.connect(path)) as standalone:
        standalone.execute("PRAGMA journal_mode=DELETE")
    for suffix in ("-wal", "-shm", "-journal"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    identity = inspect_schema_identity(sqlite3.connect(path))
    record = migration_auth.MigrationApprovalRecord(
        source_file_identity=migration_auth.source_file_identity(path),
        source_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        expected_application_id=APPLICATION_ID, expected_schema_version=3,
        schema_fingerprint=identity.fingerprint, selected_profile="current-v3",
        operation=migration_auth.CURRENT_SCHEMA_MIGRATION, target_schema_version=CURRENT_SCHEMA_VERSION,
        operator_identifier="synthetic-operator", approval_reference="SYNTHETIC-APPROVAL",
        approved_at_utc="2026-12-11T10:00:00Z",
        provenance_acknowledgement=migration_auth.PROVENANCE_ACKNOWLEDGEMENT)
    migration_auth.validate_approval_record(record, path)
    invalid_records = [
        replace(record, source_sha256="0" * 64),
        replace(record, operation=migration_auth.LEGACY_MIGRATION),
        replace(record, selected_profile="legacy-core-v1"),
        replace(record, expected_application_id=APPLICATION_ID + 1),
    ]
    for invalid in invalid_records:
        with pytest.raises(restore.RestorePreparationError):
            restore.migrate_v3_staging(path, invalid)
        with closing(sqlite3.connect(path)) as unchanged:
            assert inspect_schema_identity(unchanged).profile == "current-v3"
    original_execute = schema_migration._execute_complete_statements
    def fail_after_v4_ddl(connection, script):
        original_execute(connection, script)
        raise RuntimeError("synthetic staged migration interruption")
    monkeypatch.setattr(schema_migration, "_execute_complete_statements", fail_after_v4_ddl)
    with pytest.raises(RuntimeError, match="synthetic staged"):
        restore.migrate_v3_staging(path, record)
    monkeypatch.setattr(schema_migration, "_execute_complete_statements", original_execute)
    with closing(sqlite3.connect(path)) as rolled_back:
        assert inspect_schema_identity(rolled_back).profile == "current-v3"
    restore.migrate_v3_staging(path, record)
    _assert_current(path)
    with closing(sqlite3.connect(path)) as check:
        assert check.execute("SELECT subject FROM emails").fetchone()[0] == "Preserve"
        assert tuple(check.execute("SELECT revision,cursor_url FROM graph_delta_cursors").fetchone()) == (
            7, "https://graph.microsoft.com/v1.0/users/shared@example.test/mailFolders/inbox/messages/delta")
    backup_path = tmp_path / "v4-backups"
    backup_path.mkdir()
    artifact = restore.backup.create_backup(path, backup_path)
    assert restore.backup.verify_backup_profile(artifact) == "current"
    restored = restore.prepare_restore(artifact, tmp_path / "v4-restored.db")
    assert restore.backup.verify_backup_profile(restored) == "current"
    with closing(sqlite3.connect(restored)) as restored_db:
        assert restored_db.execute("SELECT subject FROM emails").fetchone()[0] == "Preserve"
        assert tuple(restored_db.execute("SELECT revision,cursor_url FROM graph_delta_cursors").fetchone()) == (
            7, "https://graph.microsoft.com/v1.0/users/shared@example.test/mailFolders/inbox/messages/delta")
