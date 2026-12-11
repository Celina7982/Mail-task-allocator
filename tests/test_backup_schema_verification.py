"""Offline schema-profile and cursor-verification tests for backup.py."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import os
from pathlib import Path
import sqlite3

import pytest

from mailtracker import backup, db, graph_delta_cursor, restore


ROOT = Path(__file__).resolve().parents[1]
ARCHIVED_SCHEMAS = {
    "legacy-core-v1": ROOT / "audit-backups/610C-4D-4B-1/db.py.pre-schema-foundations.bak",
    "legacy-ingestion-v1": ROOT / "audit-backups/610C-4D-4D-2B-1/db.py.pre-tenant-delta-cursors.bak",
}
TENANT = "123e4567-e89b-12d3-a456-426614174000"
MAILBOX = "admin@example.test"
FOLDER = "inbox"
TENANT_URL = (
    "https://graph.microsoft.com/v1.0/users/admin@example.test/"
    "mailFolders/inbox/messages/delta?$deltatoken=TEST_ONLY_CURSOR_TOKEN"
)
MAIL_URL = TENANT_URL
RAW_MIME = b"From: synthetic@example.test\r\n\r\nsynthetic body"


class DatabaseFactory:
    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.paths: dict[Path, str] = {}

    def track(self, path: Path, *, integrity: str = "ok") -> Path:
        self.paths[path] = integrity
        return path

    def current(self, name: str = "current.db", *, seed: bool = False) -> Path:
        path = self.track(self.tmp_path / name)
        connection = db.connect(str(path))
        try:
            if seed:
                seed_current(connection)
        finally:
            connection.close()
        return path

    def archived(self, profile: str, name: str | None = None, *, seed: bool = True) -> Path:
        source = ARCHIVED_SCHEMAS[profile]
        assert source.is_file(), f"Required archived schema evidence is missing: {source.name}"
        module_name = f"archived_schema_{profile}_{len(self.paths)}"
        loader = SourceFileLoader(module_name, str(source))
        spec = spec_from_loader(module_name, loader)
        historical_db = module_from_spec(spec)
        loader.exec_module(historical_db)
        live = self.track(self.tmp_path / (name or f"{profile}-live.db"))
        connection = historical_db.connect(str(live))
        try:
            if seed:
                seed_historical(connection)
        finally:
            connection.close()

        # The verifier accepts standalone backup artifacts; create the genuine
        # historical schema through SQLite's backup API, not a hand-built clone.
        artifact = self.track(self.tmp_path / f"{profile}-artifact-{len(self.paths)}.db")
        with closing(sqlite3.connect(live)) as source_connection:
            with closing(sqlite3.connect(artifact)) as destination_connection:
                source_connection.backup(destination_connection)
                destination_connection.execute("PRAGMA journal_mode=DELETE")
        return artifact

    def uncheckable_corrupt(self, name: str, content: bytes) -> Path:
        path = self.track(self.tmp_path / name, integrity="corrupt")
        path.write_bytes(content)
        return path


@pytest.fixture
def databases(tmp_path, request):
    factory = DatabaseFactory(tmp_path)

    def check_databases():
        for path, expected_integrity in factory.paths.items():
            if expected_integrity == "corrupt":
                with closing(sqlite3.connect(path)) as connection:
                    with pytest.raises(sqlite3.DatabaseError):
                        connection.execute("PRAGMA integrity_check").fetchall()
                continue
            with closing(sqlite3.connect(path)) as connection:
                results = connection.execute("PRAGMA integrity_check").fetchall()
                if expected_integrity == "ok":
                    assert results == [("ok",)], path.name
                else:
                    assert results != [("ok",)], path.name
                assert connection.execute("PRAGMA foreign_key_check").fetchall() == [], path.name

    request.addfinalizer(check_databases)
    return factory


def _insert_cursor(connection, **overrides):
    values = {
        "tenant_id": TENANT,
        "mailbox": MAILBOX,
        "folder": FOLDER,
        "state_version": 1,
        "state_kind": "DELTA",
        "cursor_url": TENANT_URL,
        "revision": 3,
        "initial_cutoff_utc": "2026-01-02T00:00:00Z",
        "active_cycle_cutoff_utc": "2026-01-02T00:00:00Z",
        "resync_generation": 2,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-02T00:00:00Z",
    }
    values.update(overrides)
    columns = tuple(values)
    connection.execute(
        f"INSERT INTO graph_delta_cursors ({','.join(columns)}) "
        f"VALUES ({','.join('?' for _ in columns)})",
        tuple(values[column] for column in columns),
    )


def seed_current(connection):
    with connection:
        connection.execute(
            "INSERT INTO staff(email,name,role) VALUES(?,?,?)",
            (MAILBOX, "Synthetic Admin", "admin"),
        )
        email_id = connection.execute(
            "INSERT INTO emails(message_id,body,recovery_version,recovery_state,attempt_count) "
            "VALUES(?,?,?,?,?)",
            ("<backup-fixture@example.test>", "synthetic", 1, "PENDING", 2),
        ).lastrowid
        task_id = connection.execute(
            "INSERT INTO tasks(staff_email,email_id,title,created_at,due_date) VALUES(?,?,?,?,?)",
            (MAILBOX, email_id, "Synthetic task", "2026-01-01", "2026-02-01"),
        ).lastrowid
        connection.execute(
            "INSERT INTO task_events(task_id,at,action) VALUES(?,?,?)",
            (task_id, "2026-01-01T00:00:00Z", "created"),
        )
        connection.execute(
            "INSERT INTO email_processing_reservations(email_id,reservation_token,reserved_at,expires_at) "
            "VALUES(?,?,?,?)",
            (email_id, "synthetic-reservation-token", "2026-01-01T00:00:00Z", "2026-01-01T00:10:00Z"),
        )
        connection.execute(
            "INSERT INTO mail_cursors(mailbox,folder,last_seen,state_version,state_kind,cursor_url,revision) "
            "VALUES(?,?,?,?,?,?,?)",
            (MAILBOX, FOLDER, "legacy-timestamp", 1, "DELTA", MAIL_URL, 4),
        )
        _insert_cursor(connection)
        quarantine_id = connection.execute(
            "INSERT INTO email_quarantine(tenant,mailbox,folder,graph_item_id,status,error_code,"
            "first_seen_at,last_seen_at,raw_mime,raw_sha256,raw_size) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "legacy-tenant-label", MAILBOX, FOLDER, "synthetic-item-1", "OPEN",
                "MIME_PARSE_FAILED", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z",
                RAW_MIME, hashlib.sha256(RAW_MIME).hexdigest(), len(RAW_MIME),
            ),
        ).lastrowid
        connection.execute(
            "INSERT INTO quarantine_events(quarantine_id,actor_kind,action,occurred_at,reason_code) "
            "VALUES(?,?,?,?,?)",
            (quarantine_id, "SYSTEM", "CREATED", "2026-01-01T00:00:00Z", "MIME_PARSE_FAILED"),
        )
        connection.execute(
            "INSERT INTO source_messages(tenant,mailbox,folder,graph_item_id,quarantine_id,status,"
            "observed_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                "legacy-tenant-label", MAILBOX, FOLDER, "synthetic-item-1", quarantine_id,
                "QUARANTINED", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z",
            ),
        )
    return email_id, task_id


def seed_historical(connection):
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    with connection:
        connection.execute(
            "INSERT INTO staff(email,name,role) VALUES(?,?,?)",
            (MAILBOX, "Archived Admin", "admin"),
        )
        email_id = connection.execute(
            "INSERT INTO emails(message_id,body) VALUES(?,?)",
            ("<archived-fixture@example.test>", "historical body"),
        ).lastrowid
        task_id = connection.execute(
            "INSERT INTO tasks(staff_email,email_id,title,created_at,due_date) VALUES(?,?,?,?,?)",
            (MAILBOX, email_id, "Archived task", "2020-01-01", "2020-02-01"),
        ).lastrowid
        connection.execute(
            "INSERT INTO mail_cursors(mailbox,folder,last_seen) VALUES(?,?,?)",
            (MAILBOX, FOLDER, "2019-12-31T00:00:00Z"),
        )
        if "email_processing_reservations" in tables:
            connection.execute(
                "INSERT INTO email_processing_reservations(email_id,reservation_token,reserved_at,expires_at) "
                "VALUES(?,?,?,?)",
                (email_id, "archived-reservation-token", "2020-01-01", "2020-01-02"),
            )
        if "task_events" in tables:
            connection.execute(
                "INSERT INTO task_events(task_id,at,action) VALUES(?,?,?)",
                (task_id, "2020-01-01", "archived-created"),
            )
        if "email_quarantine" in tables:
            quarantine_id = connection.execute(
                "INSERT INTO email_quarantine(tenant,mailbox,folder,graph_item_id,status,error_code,"
                "first_seen_at,last_seen_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    "historical-tenant-label", MAILBOX, FOLDER, "archived-item-1", "OPEN",
                    "MIME_PARSE_FAILED", "2020-01-01", "2020-01-01",
                ),
            ).lastrowid
            connection.execute(
                "INSERT INTO quarantine_events(quarantine_id,actor_kind,action,occurred_at,reason_code) "
                "VALUES(?,?,?,?,?)",
                (quarantine_id, "SYSTEM", "CREATED", "2020-01-01", "MIME_PARSE_FAILED"),
            )
            connection.execute(
                "INSERT INTO source_messages(tenant,mailbox,folder,graph_item_id,quarantine_id,status,"
                "observed_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    "historical-tenant-label", MAILBOX, FOLDER, "archived-item-1", quarantine_id,
                    "QUARANTINED", "2020-01-01", "2020-01-01",
                ),
            )


def _mutate(path: Path, callback):
    with closing(sqlite3.connect(path)) as connection:
        callback(connection)
        connection.commit()


def _assert_rejected(path: Path, *, message: str | None = None):
    if message is None:
        with pytest.raises((ValueError, sqlite3.DatabaseError)):
            backup.verify_backup_profile(path)
    else:
        with pytest.raises(ValueError, match=message):
            backup.verify_backup_profile(path)


def test_fresh_current_schema_is_accepted_and_read_only(databases):
    path = databases.current(seed=True)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    assert backup.verify_backup_profile(path) == "current"
    assert backup.verify_backup(path) is None
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("profile", tuple(ARCHIVED_SCHEMAS))
def test_authentic_archived_profiles_are_rejected_by_default_without_mutation(
    databases, tmp_path, profile
):
    path = databases.archived(profile)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    destination = tmp_path / f"new-backups-{profile}"
    with pytest.raises(ValueError, match="unsupported or partial"):
        backup.verify_backup_profile(path)
    with pytest.raises(ValueError, match="unsupported or partial"):
        backup.create_backup(path, destination)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert list(destination.glob("tracker-*.db")) == []
    assert list(destination.glob(".tracker-*.partial")) == []


@pytest.mark.parametrize("profile", tuple(ARCHIVED_SCHEMAS))
def test_historical_backup_and_restore_are_rejected_pending_authorization(
    databases, tmp_path, profile
):
    archived = databases.archived(profile)
    source_before = hashlib.sha256(archived.read_bytes()).hexdigest()
    destination = tmp_path / f"restore-{profile}.db"
    with pytest.raises(restore.RestorePreparationError, match="read-only verification"):
        restore.prepare_restore(archived, destination)
    with pytest.raises(ValueError, match="unsupported or partial"):
        backup.verify_backup_profile(archived)
    assert hashlib.sha256(archived.read_bytes()).hexdigest() == source_before
    assert not destination.exists()
    assert list(tmp_path.glob(".restore-*.partial")) == []


@pytest.mark.parametrize("profile", tuple(ARCHIVED_SCHEMAS))
def test_legacy_or_hybrid_schema_is_not_inferred_from_missing_tables(databases, profile):
    archived = databases.archived(profile, seed=False)
    _mutate(archived, lambda c: c.execute("CREATE TABLE unrelated_extra(value TEXT)"))
    _assert_rejected(archived, message="unsupported or partial")


def test_partial_current_schema_is_rejected(databases):
    path = databases.current()
    _mutate(path, lambda c: c.execute("DROP TABLE quarantine_events"))
    _assert_rejected(path, message="unsupported or partial")


def test_unknown_schema_is_rejected(databases):
    path = databases.track(databases.tmp_path / "unknown.db")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE staff(email TEXT PRIMARY KEY)")
        connection.execute("CREATE TABLE unrelated(value TEXT)")
    _assert_rejected(path)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda c: c.execute("DROP TABLE email_quarantine"),
        lambda c: c.execute("DROP TABLE source_messages"),
        lambda c: c.execute("DROP TABLE graph_delta_cursors"),
    ],
    ids=["quarantine", "source-messages", "tenant-cursors"],
)
def test_partial_quarantine_or_tenant_schema_is_rejected(databases, mutation):
    path = databases.current()
    _mutate(path, mutation)
    _assert_rejected(path, message="unsupported or partial")


def test_missing_recovery_metadata_column_is_rejected(databases):
    path = databases.current()
    _mutate(path, lambda c: c.execute("ALTER TABLE emails DROP COLUMN last_attempt_at"))
    _assert_rejected(path, message="unsupported or partial")


def test_missing_critical_index_or_trigger_is_rejected(databases, request):
    for object_type, name in (
        ("index", "idx_graph_delta_cursors_state_updated"),
        ("trigger", "trg_graph_delta_cursor_no_replacement_insert"),
    ):
        path = databases.current(f"missing-{object_type}.db")
        _mutate(path, lambda c, n=name, t=object_type: c.execute(f"DROP {t.upper()} {n}"))
        _assert_rejected(path, message="unsupported or partial")


@pytest.mark.parametrize("object_type", ["index", "trigger"])
def test_same_name_materially_altered_index_or_trigger_is_rejected(databases, object_type):
    path = databases.current(f"altered-{object_type}.db")
    if object_type == "index":
        def alter(connection):
            connection.execute("DROP INDEX idx_graph_delta_cursors_state_updated")
            connection.execute(
                "CREATE INDEX idx_graph_delta_cursors_state_updated "
                "ON graph_delta_cursors(state_kind)"
            )
        _mutate(path, alter)
    else:
        def alter(connection):
            connection.execute("DROP TRIGGER trg_graph_delta_cursor_no_replacement_insert")
            connection.execute(
                "CREATE TRIGGER trg_graph_delta_cursor_no_replacement_insert "
                "BEFORE INSERT ON graph_delta_cursors BEGIN SELECT 1; END"
            )
        _mutate(path, alter)
    _assert_rejected(path, message="unsupported or partial")


def test_same_name_altered_table_constraints_are_rejected(databases):
    path = databases.current()
    with closing(sqlite3.connect(path)) as connection:
        objects = connection.execute(
            "SELECT type,name,sql FROM sqlite_master WHERE tbl_name='graph_delta_cursors' "
            "AND type IN ('index','trigger') AND sql IS NOT NULL"
        ).fetchall()
        table_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='graph_delta_cursors'"
        ).fetchone()[0]
        altered_sql = table_sql.replace("CHECK (state_version = 1)", "CHECK (state_version >= 1)")
        assert altered_sql != table_sql
        connection.execute("DROP TABLE graph_delta_cursors")
        connection.execute(altered_sql)
        for _kind, _name, sql in objects:
            connection.execute(sql)
        connection.commit()
    _assert_rejected(path, message="unsupported or partial")


@pytest.mark.parametrize("invalid", ["uuid", "url_scope"])
def test_semantically_invalid_tenant_cursor_is_rejected_without_token_leakage(
    databases, caplog, invalid
):
    path = databases.current()
    token = "VERIFICATION_SECRET_CURSOR_TOKEN"
    if invalid == "uuid":
        values = {"tenant_id": "not-a-uuid"}
    else:
        values = {"cursor_url": f"https://example.invalid/?$deltatoken={token}"}
    _mutate(path, lambda c: _insert_cursor(c, **values))
    caplog.set_level("DEBUG")
    with pytest.raises(ValueError) as caught:
        backup.verify_backup_profile(path)
    exception_text = [repr(caught.value), str(caught.value)]
    chain = caught.value.__cause__ or caught.value.__context__
    while chain is not None:
        exception_text.extend((repr(chain), str(chain)))
        chain = chain.__cause__ or chain.__context__
    assert token not in " ".join(exception_text)
    assert token not in caplog.text


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state_version", 9),
        ("state_kind", "UNSUPPORTED"),
        ("revision", -1),
        ("resync_generation", -1),
        ("initial_cutoff_utc", "not-a-canonical-date"),
        ("active_cycle_cutoff_utc", "not-a-canonical-date"),
    ],
)
def test_invalid_persisted_cursor_fields_are_rejected(databases, field, value):
    path = databases.current()
    databases.paths[path] = "invalid-check"
    def insert_invalid(connection):
        connection.execute("PRAGMA ignore_check_constraints=ON")
        overrides = {field: value}
        if field in {"initial_cutoff_utc", "active_cycle_cutoff_utc"}:
            overrides["initial_cutoff_utc"] = value
            overrides["active_cycle_cutoff_utc"] = value
        _insert_cursor(connection, **overrides)
        connection.execute("PRAGMA ignore_check_constraints=OFF")
    _mutate(path, insert_invalid)
    _assert_rejected(path)


def test_active_cutoff_after_initial_cutoff_is_rejected(databases):
    path = databases.current()
    def insert_invalid(connection):
        trigger_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='trg_graph_delta_cursor_cutoff_order_insert'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER trg_graph_delta_cursor_cutoff_order_insert")
        _insert_cursor(
            connection,
            initial_cutoff_utc="2026-01-01T00:00:00Z",
            active_cycle_cutoff_utc="2026-01-02T00:00:00Z",
        )
        connection.execute(trigger_sql)
    _mutate(path, insert_invalid)
    _assert_rejected(path, message="invalid tenant cursor state")


def test_valid_current_cursors_are_accepted_but_unmarked_legacy_is_rejected(databases):
    current = databases.current(seed=True)
    assert backup.verify_backup_profile(current) == "current"
    archived = databases.archived("legacy-core-v1")
    _assert_rejected(archived, message="unsupported or partial")
    with closing(sqlite3.connect(current)) as connection:
        connection.row_factory = sqlite3.Row
        legacy = graph_delta_cursor.load_cursor_state(connection, MAILBOX, FOLDER)
        tenant = graph_delta_cursor.load_tenant_cursor_state(connection, TENANT, MAILBOX, FOLDER)
    assert legacy is not None and tenant is not None
    assert "TEST_ONLY_CURSOR_TOKEN" not in repr(legacy)
    assert "TEST_ONLY_CURSOR_TOKEN" not in repr(tenant)


def test_current_restore_round_trip_preserves_records_and_source(databases, tmp_path):
    source = databases.current("restore-live.db")
    with closing(db.connect(str(source))) as connection:
        seed_current(connection)
        connection.commit()
    snapshot = backup.create_backup(source, tmp_path / "snapshots")
    source_hash = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    destination = tmp_path / "restored-current.db"

    assert restore.prepare_restore(snapshot, destination) == destination
    assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == source_hash
    assert backup.verify_backup_profile(destination) == "current"
    with closing(sqlite3.connect(destination)) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT message_id FROM emails").fetchall() == [
            ("<backup-fixture@example.test>",)
        ]
        assert connection.execute(
            "SELECT reservation_token FROM email_processing_reservations"
        ).fetchall() == [("synthetic-reservation-token",)]
        assert connection.execute("SELECT status FROM source_messages").fetchall() == [
            ("QUARANTINED",)
        ]
        assert connection.execute("SELECT action FROM quarantine_events").fetchall() == [
            ("CREATED",)
        ]
        assert connection.execute("SELECT raw_mime FROM email_quarantine").fetchall() == [
            (RAW_MIME,)
        ]
        assert connection.execute(
            "SELECT state_kind,revision,resync_generation FROM graph_delta_cursors"
        ).fetchall() == [("DELTA", 3, 2)]
    assert list(tmp_path.glob(".restore-*.partial")) == []
    assert not any(Path(str(destination) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))


def test_restore_interrupted_copy_cleans_staging_and_publishes_nothing(
    databases, tmp_path, monkeypatch
):
    source = databases.current("interrupted-restore-source.db")
    snapshot = backup.create_backup(source, tmp_path / "snapshots")
    source_hash = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    destination = tmp_path / "interrupted-restore.db"
    original_copy = restore._copy_to_staging

    def fail_after_copy(source_path, descriptor):
        original_copy(source_path, descriptor)
        raise OSError("synthetic copy interruption")

    monkeypatch.setattr(restore, "_copy_to_staging", fail_after_copy)
    with pytest.raises(restore.RestorePreparationError, match="Restore preparation failed"):
        restore.prepare_restore(snapshot, destination)
    assert not destination.exists()
    assert list(tmp_path.glob(".restore-*.partial")) == []
    assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == source_hash


def test_restore_post_publish_verification_failure_removes_current_run_link(
    databases, tmp_path, monkeypatch
):
    source = databases.current("publish-failure-source.db")
    snapshot = backup.create_backup(source, tmp_path / "snapshots")
    destination = tmp_path / "publish-failure-restore.db"
    verify = backup.verify_backup_profile
    calls = 0

    def fail_after_publication(path):
        nonlocal calls
        calls += 1
        if calls == 4:
            raise ValueError("synthetic published verification failure")
        return verify(path)

    monkeypatch.setattr(backup, "verify_backup_profile", fail_after_publication)
    with pytest.raises(restore.RestorePreparationError, match="Restore preparation failed"):
        restore.prepare_restore(snapshot, destination)
    assert calls == 4
    assert not destination.exists()
    assert list(tmp_path.glob(".restore-*.partial")) == []


@pytest.mark.parametrize("collision", ["database", "wal-sidecar"])
def test_restore_destination_collision_preserves_existing_artifacts(
    databases, tmp_path, collision
):
    source = databases.current(f"collision-source-{collision}.db")
    snapshot = backup.create_backup(source, tmp_path / "snapshots")
    destination = tmp_path / f"collision-{collision}.db"
    occupied = destination if collision == "database" else Path(str(destination) + "-wal")
    occupied.write_bytes(b"preserve-existing-artifact")
    before = occupied.read_bytes()

    with pytest.raises(restore.RestorePreparationError, match="already exists"):
        restore.prepare_restore(snapshot, destination)
    assert occupied.read_bytes() == before
    assert not destination.exists() if collision == "wal-sidecar" else True
    assert list(tmp_path.glob(".restore-*.partial")) == []


def test_current_backup_publishes_wal_commits_and_preserves_related_records(databases, tmp_path):
    source = databases.current("wal-source.db")
    writer = db.connect(str(source))
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        _ids = seed_current(writer)
        wal = Path(str(source) + "-wal")
        assert wal.is_file() and wal.stat().st_size > 0
        snapshot = backup.create_backup(source, tmp_path / "snapshots")
        assert backup.verify_backup_profile(snapshot) == "current"
        with closing(sqlite3.connect(snapshot)) as restored:
            assert restored.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert restored.execute("PRAGMA foreign_key_check").fetchall() == []
            assert restored.execute(
                "SELECT state_kind,revision,initial_cutoff_utc,active_cycle_cutoff_utc,resync_generation "
                "FROM graph_delta_cursors"
            ).fetchall() == [("DELTA", 3, "2026-01-02T00:00:00Z", "2026-01-02T00:00:00Z", 2)]
            assert restored.execute(
                "SELECT reservation_token FROM email_processing_reservations"
            ).fetchall() == [("synthetic-reservation-token",)]
            assert restored.execute("SELECT status FROM source_messages").fetchall() == [("QUARANTINED",)]
            assert restored.execute("SELECT action FROM quarantine_events").fetchall() == [("CREATED",)]
            assert restored.execute("SELECT raw_mime FROM email_quarantine").fetchall() == [(RAW_MIME,)]
            assert restored.execute("SELECT recovery_state FROM emails").fetchall() == [("PENDING",)]
    finally:
        writer.close()


def test_invalid_snapshot_is_not_published_and_source_verification_is_read_only(
    databases, tmp_path
):
    path = databases.current()
    _mutate(path, lambda c: c.execute("DROP INDEX idx_graph_delta_cursors_state_updated"))
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="unsupported or partial"):
        backup.create_backup(path, tmp_path / "invalid-output")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert list((tmp_path / "invalid-output").glob("tracker-*.db")) == []


def test_staged_verification_failure_removes_only_current_run_staging(
    databases, tmp_path, monkeypatch
):
    source = databases.current()
    destination = tmp_path / "snapshots"
    verify = backup._verify
    calls = 0
    def fail_staged(connection):
        nonlocal calls
        calls += 1
        profile = verify(connection)
        if calls == 2:
            raise ValueError("synthetic staged verification failure")
        return profile
    monkeypatch.setattr(backup, "_verify", fail_staged)
    with pytest.raises(ValueError, match="staged verification failure"):
        backup.create_backup(source, destination)
    assert list(destination.glob("tracker-*.db")) == []
    assert list(destination.glob(".tracker-*.partial")) == []


def test_existing_backup_destination_is_preserved(databases, tmp_path, monkeypatch):
    source = databases.current()

    class FixedDatetime:
        @staticmethod
        def now(tz):
            return datetime(2026, 11, 30, tzinfo=timezone.utc)

    monkeypatch.setattr(backup, "datetime", FixedDatetime)
    first = backup.create_backup(source, tmp_path / "snapshots")
    original = first.read_bytes()
    with pytest.raises(FileExistsError):
        backup.create_backup(source, first.parent)
    assert first.read_bytes() == original


def test_corrupt_file_is_rejected_and_explicitly_marked_uncheckable(databases):
    path = databases.uncheckable_corrupt("corrupt.db", b"not a SQLite file")
    with pytest.raises(sqlite3.DatabaseError):
        backup.verify_backup_profile(path)
