"""Online backup checks use only temporary SQLite databases."""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import os
import shutil
import sqlite3
import subprocess
import sys
import threading

import pytest
import yaml

from mailtracker import backup, db
from mailtracker import __main__ as cli
from mailtracker.config import Staff


@pytest.fixture
def live_db(tmp_path):
    path = tmp_path / "live.db"
    connection = db.connect(str(path))
    connection.execute("PRAGMA wal_autocheckpoint=0")
    db.sync_staff(connection, [Staff(name="Admin", email="admin@example.test", role="admin")])
    with connection:
        tid = connection.execute(
            "INSERT INTO tasks(staff_email,title,created_at,due_date) VALUES (?,?,?,?)",
            ("admin@example.test", "Committed", db.now(), "2099-01-01")).lastrowid
        db.log_event(connection, tid, "created")
    yield path, connection, tid
    connection.close()


def test_backup_restores_committed_wal_without_uncommitted_data(live_db, tmp_path):
    path, writer, tid = live_db
    assert Path(str(path) + "-wal").stat().st_size > 0
    schema = writer.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
    writer.execute("UPDATE tasks SET title='Uncommitted' WHERE id=?", (tid,))
    db.log_event(writer, tid, "uncommitted")
    snapshot = backup.create_backup(path, tmp_path / "snapshots")
    writer.rollback()
    restored = tmp_path / "restored.db"
    shutil.copyfile(snapshot, restored)
    backup.verify_backup(restored)
    with closing(sqlite3.connect(restored)) as connection:
        assert connection.execute("SELECT title FROM tasks").fetchall() == [("Committed",)]
        assert connection.execute("SELECT action FROM task_events").fetchall() == [("created",)]
        assert connection.execute("SELECT name FROM staff").fetchall() == [("Admin",)]
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall() == [tuple(r) for r in schema]
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert not Path(str(snapshot) + "-wal").exists()
    assert not Path(str(snapshot) + "-shm").exists()


def test_writes_during_backup_remain_atomic(live_db, tmp_path):
    path, writer, tid = live_db
    with writer:
        writer.executemany("INSERT INTO emails(message_id,body) VALUES (?,?)",
                           [(f"<padding-{i}@test>", "x" * 20000) for i in range(150)])
    wrote = False

    def progress(status, remaining, total):
        nonlocal wrote
        if not wrote and remaining:
            with writer:
                writer.execute("UPDATE tasks SET title='During backup' WHERE id=?", (tid,))
                db.log_event(writer, tid, "updated")
            wrote = True

    snapshot = backup.create_backup(path, tmp_path / "snapshots", progress=progress)
    assert wrote
    backup.verify_backup(snapshot)
    with closing(sqlite3.connect(snapshot)) as connection:
        title = connection.execute("SELECT title FROM tasks").fetchone()[0]
        actions = [r[0] for r in connection.execute("SELECT action FROM task_events ORDER BY id")]
        assert (title, actions) in [
            ("Committed", ["created"]), ("During backup", ["created", "updated"])]


def test_timestamp_collision_never_overwrites(live_db, tmp_path, monkeypatch):
    path, _, _ = live_db

    class FrozenDatetime:
        @staticmethod
        def now(tz):
            return datetime(2026, 11, 13, tzinfo=timezone.utc)

    monkeypatch.setattr(backup, "datetime", FrozenDatetime)
    snapshot = backup.create_backup(path, tmp_path / "snapshots")
    original = snapshot.read_bytes()
    with pytest.raises(FileExistsError):
        backup.create_backup(path, snapshot.parent)
    assert snapshot.read_bytes() == original
    backup.verify_backup(snapshot)


def test_missing_source_is_not_created(tmp_path):
    source = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        backup.create_backup(source, tmp_path / "snapshots")
    assert not source.exists()
    assert not (tmp_path / "snapshots").exists()


def test_foreign_key_failure_rejects_and_removes_snapshot(live_db, tmp_path):
    path, writer, _ = live_db
    writer.execute("PRAGMA foreign_keys=OFF")
    with writer:
        writer.execute("INSERT INTO task_events(task_id,at,action) VALUES (99999,?,?)", (db.now(), "orphan"))
    with pytest.raises(ValueError, match="foreign_key_check"):
        backup.create_backup(path, tmp_path / "snapshots")
    assert list((tmp_path / "snapshots").iterdir()) == []
    with pytest.raises(ValueError, match="foreign_key_check"):
        backup.verify_backup(path)


def test_corrupt_source_fails_without_leaving_snapshot(tmp_path):
    path = tmp_path / "corrupt.db"
    path.write_bytes(b"this is not a SQLite database")
    with pytest.raises(sqlite3.DatabaseError):
        backup.create_backup(path, tmp_path / "snapshots")
    assert list((tmp_path / "snapshots").iterdir()) == []


def test_empty_database_is_not_accepted_as_a_restorable_backup(tmp_path):
    path = tmp_path / "empty.db"
    path.touch()
    with pytest.raises(ValueError, match="missing tracker tables"):
        backup.verify_backup(path)
    with pytest.raises(ValueError, match="missing tracker tables"):
        backup.create_backup(path, tmp_path / "snapshots")
    assert list((tmp_path / "snapshots").iterdir()) == []


def test_retention_deletes_only_old_verified_matching_backups(live_db, tmp_path):
    path, _, _ = live_db
    directory = tmp_path / "snapshots"
    newest = backup.create_backup(path, directory)
    older = directory / "tracker-20200101T000000000000Z.db"
    shutil.copyfile(newest, older)
    unexpected = directory / "notes.db"
    unexpected.write_text("preserve", encoding="utf-8")
    corrupt = directory / "tracker-20190101T000000000000Z.db"
    corrupt.write_text("not sqlite", encoding="utf-8")

    removed = backup.prune_backups(directory, 1, newest)

    assert removed == [older]
    assert newest.exists() and unexpected.exists() and corrupt.exists()


def test_retention_requires_positive_count(live_db, tmp_path):
    path, _, _ = live_db
    newest = backup.create_backup(path, tmp_path / "snapshots")
    with pytest.raises(ValueError, match="positive integer"):
        backup.prune_backups(newest.parent, 0, newest)


def test_verifying_missing_backup_does_not_create_file(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        backup.verify_backup(path)
    assert not path.exists()


def test_integrity_failure_rejects_and_removes_snapshot(live_db, tmp_path, monkeypatch):
    path, _, _ = live_db
    verify = backup._verify

    def fail(connection):
        verify(connection)
        raise ValueError("Backup failed SQLite integrity_check")

    monkeypatch.setattr(backup, "_verify", fail)
    with pytest.raises(ValueError, match="integrity_check"):
        backup.create_backup(path, tmp_path / "snapshots")
    assert list((tmp_path / "snapshots").iterdir()) == []


@pytest.mark.parametrize("override", [False, True])
def test_cli_uses_config_or_destination_without_setup(live_db, tmp_path, monkeypatch, capsys, override):
    path, writer, _ = live_db
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"database": str(path), "backup_directory": "configured"}))
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "_setup", lambda args: pytest.fail("backup must not sync staff or migrate"))
    args = ["--config", str(config), "backup"]
    if override:
        args.extend(["--destination", str(tmp_path / "override")])
    before = writer.execute("SELECT * FROM staff").fetchall()
    cli.main(args)
    destination = tmp_path / ("override" if override else "configured")
    [snapshot] = destination.glob("tracker-*.db")
    backup.verify_backup(snapshot)
    assert "Verified backup:" in capsys.readouterr().out
    assert [tuple(r) for r in writer.execute("SELECT * FROM staff")] == [tuple(r) for r in before]
    if override:
        assert not (tmp_path / "configured").exists()


def test_cli_missing_database_exits_with_failure(tmp_path, capsys):
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"database": str(tmp_path / "missing.db"),
                                    "backup_directory": str(tmp_path / "snapshots")}))
    with pytest.raises(SystemExit, match="Backup failed"):
        cli.main(["--config", str(config), "backup"])
    assert "Verified backup:" not in capsys.readouterr().out


def test_only_verified_closed_staging_is_published(live_db, tmp_path, monkeypatch):
    path, _, _ = live_db
    directory = tmp_path / "snapshots"
    link = backup.os.link
    checked = []
    verify = backup.verify_backup

    def check_staging(staging):
        assert staging.suffix == ".partial"
        assert list(directory.glob("tracker-*.db")) == []
        verify(staging)
        checked.append(staging)

    def publish(staging, target):
        assert checked == [staging]
        verify(staging)
        # Exclusive access proves the SQLite connection has been closed.
        with closing(sqlite3.connect(staging, timeout=0)) as connection:
            connection.execute("BEGIN EXCLUSIVE")
        link(staging, target)

    monkeypatch.setattr(backup, "verify_backup", check_staging)
    monkeypatch.setattr(backup.os, "link", publish)
    target = backup.create_backup(path, directory)
    verify(target)
    assert list(directory.iterdir()) == [target]


def test_concurrent_publication_cannot_overwrite(live_db, tmp_path, monkeypatch):
    path, _, _ = live_db
    directory = tmp_path / "snapshots"
    barrier = threading.Barrier(2)
    link = backup.os.link

    class FrozenDatetime:
        @staticmethod
        def now(tz):
            return datetime(2026, 11, 13, tzinfo=timezone.utc)

    def simultaneous_link(source, target):
        barrier.wait(timeout=10)
        return link(source, target)

    def create():
        try:
            return backup.create_backup(path, directory)
        except FileExistsError:
            return None

    monkeypatch.setattr(backup, "datetime", FrozenDatetime)
    monkeypatch.setattr(backup.os, "link", simultaneous_link)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: create(), range(2)))
    assert sum(result is not None for result in results) == 1
    [target] = directory.iterdir()
    backup.verify_backup(target)
    assert target.suffix == ".db"


def test_publication_error_cleans_staging(live_db, tmp_path, monkeypatch):
    path, _, _ = live_db
    directory = tmp_path / "snapshots"

    def unsupported(*args):
        raise OSError("hard links unsupported")

    monkeypatch.setattr(backup.os, "link", unsupported)
    with pytest.raises(OSError, match="hard links unsupported"):
        backup.create_backup(path, directory)
    assert list(directory.iterdir()) == []


def test_process_interruption_never_exposes_final_filename(live_db, tmp_path):
    path, _, _ = live_db
    directory = tmp_path / "snapshots"
    code = """
import os
import sys
from mailtracker.backup import create_backup
def interrupt(*args):
    os._exit(23)
create_backup(sys.argv[1], sys.argv[2], progress=interrupt)
"""
    result = subprocess.run([sys.executable, "-B", "-c", code, str(path), str(directory)],
                            cwd=Path(__file__).resolve().parent.parent, capture_output=True, timeout=30)
    assert result.returncode == 23, result.stderr
    assert list(directory.glob("tracker-*.db")) == []
    assert list(directory.glob("*.partial"))


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
@pytest.mark.parametrize("nested", [False, True])
def test_database_and_sidecar_destinations_are_rejected(live_db, suffix, nested):
    path, writer, _ = live_db
    destination = Path(str(path) + suffix)
    if nested:
        destination = destination / "backups"
    before = [tuple(r) for r in writer.execute("SELECT * FROM tasks")]
    with pytest.raises(ValueError, match="conflicts with the live database"):
        backup.create_backup(path, destination)
    assert [tuple(r) for r in writer.execute("SELECT * FROM tasks")] == before
    assert not Path(str(path) + "-journal").exists()


@pytest.mark.parametrize("nested", [False, True])
def test_regular_file_is_not_a_destination_directory(live_db, tmp_path, nested):
    path, _, _ = live_db
    file = tmp_path / "not-a-directory"
    file.write_bytes(b"preserve me")
    with pytest.raises(ValueError, match="must be directories"):
        backup.create_backup(path, file / "nested" if nested else file)
    assert file.read_bytes() == b"preserve me"


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_existing_output_or_sidecar_is_preserved(live_db, tmp_path, monkeypatch, suffix):
    path, _, _ = live_db

    class FrozenDatetime:
        @staticmethod
        def now(tz):
            return datetime(2026, 11, 13, tzinfo=timezone.utc)

    monkeypatch.setattr(backup, "datetime", FrozenDatetime)
    directory = tmp_path / "snapshots"
    directory.mkdir()
    existing = directory / ("tracker-20261113T000000000000Z.db" + suffix)
    existing.write_bytes(b"preserve me")
    with pytest.raises(FileExistsError):
        backup.create_backup(path, directory)
    assert list(directory.iterdir()) == [existing]
    assert existing.read_bytes() == b"preserve me"


@pytest.mark.parametrize("kind", ["directory", "database", "parent_traversal"])
def test_symlink_destination_aliases_are_rejected(live_db, tmp_path, kind):
    path, _, _ = live_db
    real = tmp_path / "real-directory"
    real.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(path if kind == "database" else real, target_is_directory=kind != "database")
    except OSError as exc:
        pytest.skip(f"Symlink creation unavailable: {exc}")
    destination = alias / ".." / "snapshots" if kind == "parent_traversal" else alias
    with pytest.raises(ValueError, match="symlinks or junctions"):
        backup.create_backup(path, destination)
    assert not (tmp_path / "snapshots").exists()
    assert list(real.iterdir()) == []


def test_hardlink_alias_to_live_database_is_rejected(live_db, tmp_path):
    path, _, _ = live_db
    alias = tmp_path / "database-alias"
    os.link(path, alias)
    with pytest.raises(ValueError, match="must be directories"):
        backup.create_backup(path, alias)


@pytest.mark.skipif(os.name != "nt", reason="Windows junction policy")
@pytest.mark.parametrize("parent_traversal", [False, True])
def test_windows_junction_destination_is_rejected(live_db, tmp_path, parent_traversal):
    path, _, _ = live_db
    real = tmp_path / "real directory"
    real.mkdir()
    alias = tmp_path / "junction alias"
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(real)],
                            capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert alias.is_junction()
    destination = alias / ".." / "snapshots" if parent_traversal else alias
    with pytest.raises(ValueError, match="symlinks or junctions"):
        backup.create_backup(path, destination)
    assert list(real.iterdir()) == []
    assert not (tmp_path / "snapshots").exists()


def test_live_database_cannot_be_an_output_sidecar(tmp_path, monkeypatch):
    class FrozenDatetime:
        @staticmethod
        def now(tz):
            return datetime(2026, 11, 13, tzinfo=timezone.utc)

    monkeypatch.setattr(backup, "datetime", FrozenDatetime)
    path = tmp_path / "tracker-20261113T000000000000Z.db-wal"
    with closing(db.connect(str(path))) as connection:
        with pytest.raises(ValueError, match="output conflicts"):
            backup.create_backup(path, tmp_path)
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_new_nested_backup_directory_is_supported(live_db, tmp_path):
    path, _, _ = live_db
    directory = tmp_path / "new" / "nested backups"
    target = backup.create_backup(path, directory)
    assert target.parent == directory
    backup.verify_backup(target)
