"""Offline preparation of a verified current-schema SQLite restore artifact.

This module never changes application configuration or controls a service. It
copies a verified standalone backup to an isolated sibling staging file,
verifies it, and publishes it with an atomic create-only link.
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import stat
import tempfile
from typing import Any

from . import backup, schema_migration
from .schema_identity import SchemaIdentity, SchemaIdentityError, SchemaIdentityKind, inspect_schema_identity


_SIDECARS = ("-wal", "-shm", "-journal")


class RestorePreparationError(ValueError):
    """Sanitized restore-preparation failure; messages contain no database data."""


def _is_reparse_point(path: Path) -> bool:
    try:
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            return True
        if not path.exists():
            return False
        attributes = getattr(path.stat(), "st_file_attributes", 0)
        return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    except OSError:
        return True


def _absolute_unambiguous(value: str | os.PathLike[str], *, must_exist: bool) -> Path:
    if value is None or not os.fspath(value).strip():
        raise RestorePreparationError("An explicit source and destination path are required")
    path = Path(value)
    if not path.is_absolute() or any(part in (".", "..") for part in path.parts):
        raise RestorePreparationError("Restore paths must be absolute and unambiguous")
    if str(path).startswith(("\\\\?\\", "\\\\.\\")):
        raise RestorePreparationError("Device paths are not supported")

    # Reject reparse points in every existing path component before resolving.
    components = (path, *path.parents)
    for component in components:
        if _is_reparse_point(component):
            raise RestorePreparationError("Restore paths cannot traverse reparse points")
    try:
        resolved = path.resolve(strict=must_exist)
    except (OSError, RuntimeError):
        raise RestorePreparationError("Restore path cannot be resolved") from None
    return resolved


def _sidecar_paths(path: Path) -> tuple[Path, ...]:
    return tuple(Path(str(path) + suffix) for suffix in _SIDECARS)


def _require_no_sidecars(path: Path, label: str) -> None:
    if any(os.path.lexists(item) for item in _sidecar_paths(path)):
        raise RestorePreparationError(f"{label} must be a standalone SQLite artifact without sidecars")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _copy_to_staging(source: Path, descriptor: int) -> None:
    # The target is an exclusive tempfile sibling. Stream to it, flush, and
    # fsync before validating; no SQLite connection is open during the copy.
    with os.fdopen(descriptor, "wb") as dst, source.open("rb") as src:
        while True:
            block = src.read(1024 * 1024)
            if not block:
                break
            dst.write(block)
        dst.flush()
        os.fsync(dst.fileno())


def _sql_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _typed_value(value: Any) -> list[Any]:
    if value is None:
        return ["null"]
    if isinstance(value, bytes):
        return ["blob", value.hex()]
    if isinstance(value, int):
        return ["integer", str(value)]
    if isinstance(value, float):
        return ["real", value.hex()]
    if isinstance(value, str):
        return ["text", value]
    raise RestorePreparationError("Legacy row preservation check encountered an unsupported value")


def _row_fingerprints_from_connection(
    connection: sqlite3.Connection,
    preserve_columns: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, tuple[tuple[str, ...], int, str]]:
    """Hash each existing table's original columns and rows without logging data."""
    fingerprints: dict[str, tuple[tuple[str, ...], int, str]] = {}
    names = [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )]
    for table in names:
        info = connection.execute(f"PRAGMA table_info({_sql_identifier(table)})").fetchall()
        available = tuple(row[1] for row in info)
        columns = (preserve_columns or {}).get(table, available)
        if not columns or any(name not in available for name in columns):
            raise RestorePreparationError("Legacy schema table could not be inspected")
        primary = tuple(row[1] for row in sorted((r for r in info if r[5]), key=lambda r: r[5]))
        order = primary or columns
        selection = ",".join(_sql_identifier(name) for name in columns)
        ordering = ",".join(_sql_identifier(name) for name in order)
        cursor = connection.execute(
            f"SELECT {selection} FROM {_sql_identifier(table)} ORDER BY {ordering}"
        )
        digest = hashlib.sha256()
        count = 0
        for row in cursor:
            encoded = json.dumps(
                [_typed_value(value) for value in row], ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
            count += 1
        fingerprints[table] = (columns, count, digest.hexdigest())
    return fingerprints


def _existing_row_fingerprints(
    path: Path,
    preserve_columns: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, tuple[tuple[str, ...], int, str]]:
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as connection:
        return _row_fingerprints_from_connection(connection, preserve_columns)


def _same_preserved_rows(before, after) -> bool:
    return all(
        table in after
        and after[table][0] == columns
        and after[table][1:] == (count, digest)
        for table, (columns, count, digest) in before.items()
    )


def _migrate_legacy_staging(staging: Path, expected_identity: SchemaIdentity) -> None:
    """Migrate a synthetic isolated staging copy in one transaction.

    Public restore preparation intentionally does not call this while operator
    provenance and operator authorization policy remain pending.
    """
    if not isinstance(expected_identity, SchemaIdentity):
        raise RestorePreparationError("An expected staged source identity is required")
    _require_no_sidecars(staging, "Legacy staging database")
    before = _existing_row_fingerprints(staging)
    original_columns = {table: value[0] for table, value in before.items()}
    connection = None
    try:
        connection = sqlite3.connect(str(staging), timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise RestorePreparationError("Staging connection could not enable foreign keys")
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        if str(mode).lower() != "delete":
            raise RestorePreparationError("Legacy staging database must use standalone DELETE journaling")
        connection.execute("BEGIN IMMEDIATE")
        try:
            if inspect_schema_identity(connection) != expected_identity:
                raise RestorePreparationError("Staged source identity changed before migration")
            schema_migration._migrate_legacy_in_transaction(connection, expected_identity)
            after = _row_fingerprints_from_connection(connection, original_columns)
            if not _same_preserved_rows(before, after):
                raise RestorePreparationError("Legacy migration changed existing records")
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
    except SchemaIdentityError:
        raise RestorePreparationError("Staged database schema migration was rejected") from None
    except sqlite3.Error:
        raise RestorePreparationError("Staged database schema migration failed") from None
    finally:
        if connection is not None:
            connection.close()

    _require_no_sidecars(staging, "Migrated staging database")
    with closing(sqlite3.connect(staging.resolve().as_uri() + "?mode=ro", uri=True)) as check:
        if inspect_schema_identity(check).kind is not SchemaIdentityKind.MARKED_CURRENT:
            raise RestorePreparationError("Staged migration did not produce the current schema")
        if [row[0] for row in check.execute("PRAGMA integrity_check")] != ["ok"]:
            raise RestorePreparationError("Staged migration failed integrity validation")
        if check.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise RestorePreparationError("Staged migration failed foreign-key validation")


def migrate_v3_staging(staging: Path, approval_record) -> None:
    """Migrate an explicitly approved marked-v3 standalone staging database."""
    from .migration_authorization import validate_approval_record

    _require_no_sidecars(staging, "v3 staging database")
    try:
        validate_approval_record(approval_record, staging)
    except ValueError:
        raise RestorePreparationError("Staged v3 migration authorization was rejected") from None
    before = _existing_row_fingerprints(staging)
    original_columns = {table: value[0] for table, value in before.items()}
    connection = None
    try:
        connection = sqlite3.connect(str(staging), timeout=30)
        connection.execute("PRAGMA foreign_keys=ON")
        if connection.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete":
            raise RestorePreparationError("v3 staging database must use standalone DELETE journaling")
        connection.execute("BEGIN IMMEDIATE")
        # Bind the approval again after acquiring the staging writer lock. This
        # closes the validate/open gap for concurrent SQLite writers.
        validate_approval_record(approval_record, staging)
        expected = inspect_schema_identity(connection)
        if (expected.profile != "current-v3" or expected.kind is not SchemaIdentityKind.MARKED_HISTORICAL
                or expected.application_id != approval_record.expected_application_id
                or expected.user_version != approval_record.expected_schema_version
                or expected.fingerprint != approval_record.schema_fingerprint
                or approval_record.selected_profile != "current-v3"
                or approval_record.operation != "CURRENT_SCHEMA_MIGRATION"):
            raise RestorePreparationError("Staged source identity changed before migration")
        schema_migration._migrate_v3_in_transaction(connection, expected)
        after = _row_fingerprints_from_connection(connection, original_columns)
        if not _same_preserved_rows(before, after):
            raise RestorePreparationError("v3 migration changed existing records")
        connection.commit()
    except BaseException:
        if connection is not None and connection.in_transaction:
            connection.rollback()
        raise
    finally:
        if connection is not None:
            connection.close()
    _require_no_sidecars(staging, "Migrated v3 staging database")
    with closing(sqlite3.connect(staging.resolve().as_uri() + "?mode=ro", uri=True)) as check:
        if inspect_schema_identity(check).kind is not SchemaIdentityKind.MARKED_CURRENT:
            raise RestorePreparationError("Staged migration did not produce the current schema")
        if [row[0] for row in check.execute("PRAGMA integrity_check")] != ["ok"]:
            raise RestorePreparationError("Staged migration failed integrity validation")
        if check.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise RestorePreparationError("Staged migration failed foreign-key validation")


def _remove_sidecars(path: Path) -> None:
    for sidecar in _sidecar_paths(path):
        try:
            sidecar.unlink(missing_ok=True)
        except OSError:
            # The caller's final check will fail safely if cleanup did not work.
            pass


def _publish_create_only(staging: Path, destination: Path) -> None:
    # A hard link is an atomic create-if-absent operation on the same directory.
    # Unsupported filesystems fail closed; there is no replace/copy fallback.
    os.link(staging, destination)


def prepare_restore(
    source: str | os.PathLike[str],
    destination: str | os.PathLike[str],
) -> Path:
    """Prepare a verified current-schema backup at a new destination path.

    Historical profiles are rejected pending approved provenance and operator
    authorization. The result is standalone and published without overwriting.
    """
    staging: Path | None = None
    destination_path: Path | None = None
    published = False
    completed = False
    try:
        source_path = _absolute_unambiguous(source, must_exist=True)
        if not source_path.is_file():
            raise RestorePreparationError("Restore source must be a regular file")
        source_stat = source_path.stat()
        if getattr(source_stat, "st_nlink", 1) > 1:
            raise RestorePreparationError("Restore source aliases are not supported")
        _require_no_sidecars(source_path, "Restore source")

        destination_input = Path(destination)
        if destination is None or not os.fspath(destination).strip():
            raise RestorePreparationError("An explicit source and destination path are required")
        if not destination_input.is_absolute() or any(
            part in (".", "..") for part in destination_input.parts
        ):
            raise RestorePreparationError("Restore paths must be absolute and unambiguous")
        parent = _absolute_unambiguous(destination_input.parent, must_exist=True)
        if not parent.is_dir():
            raise RestorePreparationError("Restore destination parent must already exist")
        destination_path = parent / destination_input.name
        if destination_path == source_path:
            raise RestorePreparationError("Restore source and destination must be different")
        if os.path.lexists(destination_path) or any(
            os.path.lexists(item) for item in _sidecar_paths(destination_path)
        ):
            raise RestorePreparationError("Restore destination or a SQLite sidecar already exists")

        # Only a marked, complete current schema is eligible for restore.
        try:
            profile = backup.verify_backup_profile(source_path)
        except Exception:
            raise RestorePreparationError("Restore source failed read-only verification") from None
        if profile != "current":
            raise RestorePreparationError(
                "Historical restore is disabled pending approved provenance and operator authorization"
            )

        source_digest_before = _sha256_file(source_path)
        source_stat_before = source_path.stat()
        descriptor, staging_name = tempfile.mkstemp(
            prefix=".restore-", suffix=".partial", dir=parent
        )
        staging = Path(staging_name)
        _copy_to_staging(source_path, descriptor)
        staging_digest = _sha256_file(staging)
        source_digest_after = _sha256_file(source_path)
        source_stat_after = source_path.stat()
        _require_no_sidecars(source_path, "Restore source")
        if (source_digest_before != staging_digest or source_digest_before != source_digest_after
                or source_stat_before.st_size != source_stat_after.st_size
                or source_stat_before.st_mtime_ns != source_stat_after.st_mtime_ns):
            raise RestorePreparationError("Restore source changed during staging copy")

        try:
            staged_profile = backup.verify_backup_profile(staging)
        except Exception:
            raise RestorePreparationError("Staged backup failed read-only verification") from None
        if staged_profile != profile:
            raise RestorePreparationError("Staged backup schema profile changed during copy")

        try:
            final_profile = backup.verify_backup_profile(staging)
        except Exception:
            raise RestorePreparationError("Prepared restore failed final verification") from None
        if final_profile != "current":
            raise RestorePreparationError("Prepared restore is not current-schema ready")
        _require_no_sidecars(staging, "Prepared restore")
        if _sha256_file(source_path) != source_digest_before:
            raise RestorePreparationError("Original restore source changed during preparation")

        # Recheck destination and sidecars immediately before the atomic link.
        if os.path.lexists(destination_path) or any(
            os.path.lexists(item) for item in _sidecar_paths(destination_path)
        ):
            raise RestorePreparationError("Restore destination or a SQLite sidecar already exists")
        try:
            _publish_create_only(staging, destination_path)
        except FileExistsError:
            raise RestorePreparationError("Restore destination was created by another process") from None
        published = True

        # Verify the actual published name after its staging connection is gone.
        if backup.verify_backup_profile(destination_path) != "current":
            raise RestorePreparationError("Published restore failed final verification")
        _require_no_sidecars(destination_path, "Published restore")
        completed = True
        return destination_path
    except RestorePreparationError:
        raise
    except Exception:
        raise RestorePreparationError("Restore preparation failed") from None
    finally:
        if published and not completed and staging is not None and destination_path is not None:
            # Remove only our newly published link if post-publication checks
            # fail; samefile prevents deleting a path another actor replaced.
            try:
                if destination_path.exists() and staging.exists() and os.path.samefile(staging, destination_path):
                    destination_path.unlink()
            except OSError:
                pass
        if staging is not None:
            _remove_sidecars(staging)
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                pass
