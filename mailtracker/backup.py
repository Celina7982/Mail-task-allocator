"""Online SQLite snapshots and independent restore validation."""
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
import hashlib
import json
import os
import re
import sqlite3
import shutil
import tempfile
from contextlib import contextmanager

from .schema_identity import SchemaIdentityError, require_current_schema_identity


_SIDECARS = ("", "-wal", "-shm", "-journal")
_BACKUP_NAME = re.compile(r"^tracker-\d{8}T\d{12}Z\.db$")

_CORE_TABLES = {
    "staff", "users", "emails", "tasks", "task_members", "leave",
    "mail_cursors", "task_events",
}


def _destination_directory(destination, database):
    """Allow ordinary directories; reject file conflicts and symlink/junction aliases.

    Inspect the unnormalised ancestry too, so a link followed by '..' cannot
    conceal an alias. The destination must be controlled by trusted accounts.
    """
    raw = Path(destination)
    if not raw.is_absolute():
        raw = Path.cwd() / raw
    protected = {Path(str(database) + suffix) for suffix in _SIDECARS}
    for component in (raw, *raw.parents):
        if component.is_symlink() or getattr(component, "is_junction", lambda: False)():
            raise ValueError("Backup destination must not contain symlinks or junctions")
        resolved = component.resolve()
        if resolved in protected:
            raise ValueError("Backup destination conflicts with the live database or its sidecars")
        if component.exists() and not component.is_dir():
            raise ValueError("Backup destination and its parents must be directories")
    directory = raw.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _check_target(target, database):
    protected = {Path(str(database) + suffix) for suffix in _SIDECARS}
    for suffix in _SIDECARS:
        artifact = Path(str(target) + suffix)
        if artifact in protected:
            raise ValueError("Backup output conflicts with the live database or its sidecars")
        if os.path.lexists(artifact):
            raise FileExistsError(f"Backup output or sidecar already exists: {artifact}")


def _schema_fingerprint(connection):
    objects = [tuple(row) for row in connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
    )]
    serialized = json.dumps(objects, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


@lru_cache(maxsize=1)
def _current_schema_fingerprint():
    # Use the application initializer as the authority for the current schema;
    # this opens only an in-memory database and performs no file migration.
    from . import db

    with closing(db.connect(":memory:")) as connection:
        return _schema_fingerprint(connection)


def _validate_current_cursors(connection):
    from .graph_delta_cursor import load_cursor_state, load_tenant_cursor_state

    old_factory = connection.row_factory
    connection.row_factory = sqlite3.Row
    try:
        legacy_identities = connection.execute(
            "SELECT mailbox,folder FROM mail_cursors"
        ).fetchall()
        for mailbox, folder in legacy_identities:
            # Keep timestamp-only rows valid as legacy while checking any
            # versioned opaque cursor through its established validator.
            load_cursor_state(connection, mailbox, folder)
        identities = connection.execute(
            "SELECT tenant_id,mailbox,folder FROM graph_delta_cursors"
        ).fetchall()
        for tenant_id, mailbox, folder in identities:
            # The shared loader validates UUID, state/version, canonical cutoffs,
            # relationships and scoped opaque URL without exposing token text.
            load_tenant_cursor_state(connection, tenant_id, mailbox, folder)
    except Exception:
        # Never chain a cursor validator exception into a diagnostic: URL-bearing
        # database exceptions and opaque token values must not escape verification.
        raise ValueError("Backup contains invalid tenant cursor state") from None
    finally:
        connection.row_factory = old_factory


def _verify(connection):
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Backup failed SQLite integrity_check")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("Backup failed SQLite foreign_key_check")
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )}
    if not _CORE_TABLES <= tables:
        raise ValueError("Backup is missing tracker tables")

    try:
        identity = require_current_schema_identity(connection)
    except SchemaIdentityError:
        raise ValueError("Backup has an unsupported or partial schema identity") from None
    if identity.fingerprint != _current_schema_fingerprint():
        raise ValueError("Backup has an unsupported or partial schema identity")

    _validate_current_cursors(connection)
    return "current"


def verify_backup(path: str | Path) -> None:
    """Check an existing database without creating, migrating or modifying it."""
    verify_backup_profile(path)


def verify_backup_profile(path: str | Path) -> str:
    """Verify an unchanged, marked current-schema snapshot read-only.

    Historical and unmarked schemas are rejected; verification never migrates.
    """
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as connection:
        return _verify(connection)


def create_backup(database: str | Path, destination: str | Path, *, progress=None) -> Path:
    """Create a verified timestamped snapshot; refuse to replace existing files.

    Use a separate read-only source connection so application transactions and
    committed WAL pages are handled by SQLite's online backup API.
    """
    database = Path(database).resolve()
    source_uri = database.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(source_uri, uri=True, timeout=30)) as source:
        directory = _destination_directory(destination, database)
        if _verify(source) != "current":
            raise ValueError("Current-schema backup required; recognized legacy schema cannot be published")
        minimum_free = max(50 * 1024 * 1024, database.stat().st_size * 2)
        if shutil.disk_usage(directory).free < minimum_free:
            raise OSError("Insufficient free space for a verified backup")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        target = directory / f"tracker-{stamp}.db"
        _check_target(target, database)
        descriptor, name = tempfile.mkstemp(prefix=".tracker-", suffix=".partial", dir=directory)
        staging = Path(name)
        os.close(descriptor)
        try:
            with closing(sqlite3.connect(str(staging), timeout=30)) as snapshot:
                source.backup(snapshot, pages=256, progress=progress, sleep=0.05)
                # Publish a standalone database, with no WAL sidecar dependency.
                snapshot.execute("PRAGMA journal_mode=DELETE")
                if _verify(snapshot) != "current":
                    raise ValueError("Current-schema backup required; recognized legacy schema cannot be published")
            verify_backup(staging)
            _destination_directory(destination, database)
            _check_target(target, database)
            # Atomic create-if-absent, even when concurrent publishers race.
            # Unsupported filesystems fail safely; never fall back to replacing.
            os.link(staging, target)
        finally:
            for suffix in _SIDECARS:
                Path(str(staging) + suffix).unlink(missing_ok=True)
    return target


@contextmanager
def backup_lock(destination: str | Path, database: str | Path):
    """Serialize scheduled and manual backup-plus-retention runs across processes."""
    directory = _destination_directory(destination, Path(database).resolve())
    lock_path = directory / ".tracker-backup.lock"
    with lock_path.open("a+b") as lock_file:
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"0")
            lock_file.flush()
        lock_file.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            lock_file.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def prune_backups(destination: str | Path, retention: int, newest: str | Path) -> list[Path]:
    """Keep the newest verified snapshots, deleting only exact tracker timestamp names."""
    if type(retention) is not int or retention < 1:
        raise ValueError("backup_retention must be a positive integer")
    directory = Path(destination).resolve()
    newest = Path(newest).resolve()
    if newest.parent != directory or not _BACKUP_NAME.fullmatch(newest.name):
        raise ValueError("newest backup is outside the destination or has an unexpected name")
    verify_backup(newest)

    verified = []
    for candidate in directory.iterdir():
        if candidate.is_file() and _BACKUP_NAME.fullmatch(candidate.name):
            try:
                verify_backup(candidate)
            except (OSError, sqlite3.Error, ValueError):
                continue
            verified.append(candidate)
    verified.sort(key=lambda path: path.name, reverse=True)
    removed = []
    for candidate in verified[retention:]:
        if any(Path(str(candidate) + suffix).exists() for suffix in _SIDECARS[1:]):
            continue
        candidate.unlink()
        removed.append(candidate)
    return removed
