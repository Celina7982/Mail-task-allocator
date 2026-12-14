"""Read-only validation of operator-supplied migration approval records.

This module binds an operator assertion to a specific standalone SQLite file.
It does not authenticate the operator, prove provenance, establish policy
approval, write schema markers, migrate data, or authorize a migration to run.
It is deliberately not integrated into startup, backup, or restore workflows.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Final

from .schema_identity import (
    APPLICATION_ID,
    CURRENT_SCHEMA_VERSION,
    LEGACY_CORE_VERSION,
    LEGACY_INGESTION_VERSION,
    PROFILE_NAMES,
    SCHEMA_FINGERPRINTS,
    SchemaIdentityKind,
    inspect_schema_identity,
)


LEGACY_MIGRATION: Final = "LEGACY_MIGRATION"
UNMARKED_CURRENT_ADOPTION: Final = "UNMARKED_CURRENT_ADOPTION"
CURRENT_SCHEMA_MIGRATION: Final = "CURRENT_SCHEMA_MIGRATION"
PROVENANCE_ACKNOWLEDGEMENT: Final = (
    "I acknowledge that provenance is asserted and not independently proven."
)
_SUPPORTED_OPERATIONS: Final = frozenset((LEGACY_MIGRATION, UNMARKED_CURRENT_ADOPTION, CURRENT_SCHEMA_MIGRATION))
_SIDECAR_SUFFIXES: Final = ("-wal", "-shm", "-journal")
_SHA256_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_HEX_FINGERPRINT_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_OPERATOR_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:-]{0,127}$")
_APPROVAL_REFERENCE_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_UTC_FORMAT: Final = "%Y-%m-%dT%H:%M:%SZ"


class MigrationAuthorizationError(ValueError):
    """Sanitized approval-binding validation failure."""


@dataclass(frozen=True, slots=True, repr=False)
class MigrationApprovalRecord:
    """Immutable operator assertion; construction does not grant authority."""

    source_file_identity: str = field(repr=False)
    source_sha256: str = field(repr=False)
    expected_application_id: int
    expected_schema_version: int
    schema_fingerprint: str = field(repr=False)
    selected_profile: str
    operation: str
    target_schema_version: int
    operator_identifier: str = field(repr=False)
    approval_reference: str = field(repr=False)
    approved_at_utc: str = field(repr=False)
    provenance_acknowledgement: str = field(repr=False)

    def __repr__(self) -> str:
        return "MigrationApprovalRecord(<redacted>)"


def _fail(message: str) -> None:
    raise MigrationAuthorizationError(message) from None


def _is_reparse_point(path: Path) -> bool:
    try:
        details = path.lstat()
    except OSError:
        return False
    attributes = getattr(details, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(details.st_mode) or bool(attributes & reparse_flag)


def _source_file(path_value: str | os.PathLike[str]) -> tuple[Path, os.stat_result]:
    try:
        raw = os.fspath(path_value)
    except (TypeError, ValueError):
        _fail("Approval source path is invalid")
    if not isinstance(raw, str) or not raw or raw != raw.strip():
        _fail("Approval source path is invalid")

    path = Path(raw)
    if not path.is_absolute() or any(part in (".", "..") for part in path.parts):
        _fail("Approval source path must be absolute and canonical")
    if os.path.normpath(raw) != raw:
        _fail("Approval source path must use its canonical spelling")
    if raw.startswith(("\\\\?\\", "\\\\.\\")):
        _fail("Device and extended paths are not supported")
    if os.name == "nt":
        # Keep approval binding local and unambiguous; remote shares require a
        # separately approved trust and availability policy.
        if not re.match(r"^[A-Za-z]:\\", raw) or raw.startswith("\\\\"):
            _fail("Approval source must be a local absolute path")
        if ":" in raw[2:]:
            _fail("Alternate data stream paths are not supported")

    try:
        for component in (path, *path.parents):
            if _is_reparse_point(component):
                _fail("Approval source cannot traverse reparse points")
        resolved = path.resolve(strict=True)
        if os.path.normcase(os.path.abspath(raw)) != os.path.normcase(str(resolved)):
            _fail("Approval source path is not canonical")
        details = resolved.stat()
    except MigrationAuthorizationError:
        raise
    except (OSError, RuntimeError, ValueError):
        _fail("Approval source path cannot be safely inspected")

    if not stat.S_ISREG(details.st_mode):
        _fail("Approval source must be a regular file")
    if getattr(details, "st_nlink", 1) != 1:
        _fail("Approval source aliases are not supported")
    if getattr(details, "st_ino", 0) == 0:
        _fail("Stable source file identity is unavailable")
    for suffix in _SIDECAR_SUFFIXES:
        if os.path.lexists(str(resolved) + suffix):
            _fail("Approval source must be a standalone SQLite file without sidecars")
    return resolved, details


def source_file_identity(path_value: str | os.PathLike[str]) -> str:
    """Return canonical path plus OS file identity for operator-record binding.

    This helper computes a source identifier only. It does not create or
    approve an approval record.
    """
    path, details = _source_file(path_value)
    return json.dumps(
        [str(path), int(details.st_dev), int(details.st_ino)],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _stat_binding(details: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        int(details.st_dev),
        int(details.st_ino),
        int(getattr(details, "st_nlink", 1)),
        int(details.st_size),
        int(details.st_mtime_ns),
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
    except OSError:
        _fail("Approval source could not be read")
    return digest.hexdigest()


def _validate_record_fields(record: MigrationApprovalRecord) -> None:
    if type(record) is not MigrationApprovalRecord:
        _fail("A complete migration approval record is required")
    if not isinstance(record.source_file_identity, str) or not record.source_file_identity:
        _fail("Approval source identity is required")
    if not isinstance(record.source_sha256, str) or not _SHA256_RE.fullmatch(record.source_sha256):
        _fail("Approval source hash is malformed")
    if type(record.expected_application_id) is not int or type(record.expected_schema_version) is not int:
        _fail("Approval source markers are malformed")
    if not isinstance(record.schema_fingerprint, str) or not _HEX_FINGERPRINT_RE.fullmatch(record.schema_fingerprint):
        _fail("Approval schema fingerprint is malformed")
    if record.selected_profile not in PROFILE_NAMES.values():
        _fail("Approval schema profile is unsupported")
    if not isinstance(record.operation, str) or record.operation not in _SUPPORTED_OPERATIONS:
        _fail("Approval operation is unsupported")
    if type(record.target_schema_version) is not int:
        _fail("Approval target version is malformed")
    if not isinstance(record.operator_identifier, str) or not _OPERATOR_RE.fullmatch(record.operator_identifier):
        _fail("Approval operator identifier is malformed")
    if not isinstance(record.approval_reference, str) or not _APPROVAL_REFERENCE_RE.fullmatch(record.approval_reference):
        _fail("Approval reference is malformed")
    if not isinstance(record.approved_at_utc, str):
        _fail("Approval timestamp is malformed")
    try:
        parsed = datetime.strptime(record.approved_at_utc, _UTC_FORMAT)
        if parsed.strftime(_UTC_FORMAT) != record.approved_at_utc:
            raise ValueError
    except ValueError:
        _fail("Approval timestamp must be canonical UTC")
    if record.provenance_acknowledgement != PROVENANCE_ACKNOWLEDGEMENT:
        _fail("Explicit provenance acknowledgement is required")


def _validate_operation_identity(
    record: MigrationApprovalRecord,
    identity,
) -> None:
    if identity.kind in (
        SchemaIdentityKind.DAMAGED_OR_MISMATCHED,
        SchemaIdentityKind.FOREIGN_APPLICATION,
        SchemaIdentityKind.UNSUPPORTED_VERSION,
        SchemaIdentityKind.PARTIALLY_POPULATED_MARKERS,
        SchemaIdentityKind.EMPTY,
    ):
        _fail("Approval cannot bind to a damaged or unsupported schema identity")
    if (
        record.expected_application_id != identity.application_id
        or record.expected_schema_version != identity.user_version
        or record.schema_fingerprint != identity.fingerprint
        or record.selected_profile != identity.profile
    ):
        _fail("Approval does not match the inspected source identity")
    if record.target_schema_version != CURRENT_SCHEMA_VERSION:
        _fail("Approval target version is unsupported")

    if record.operation == LEGACY_MIGRATION:
        profile_versions = {
            "legacy-core-v1": LEGACY_CORE_VERSION,
            "legacy-ingestion-v1": LEGACY_INGESTION_VERSION,
        }
        if record.selected_profile not in profile_versions:
            _fail("Legacy migration operation does not match the source profile")
        if identity.kind is SchemaIdentityKind.UNMARKED_LEGACY_CANDIDATE:
            expected_markers = (0, 0)
        elif identity.kind is SchemaIdentityKind.MARKED_HISTORICAL:
            expected_markers = (APPLICATION_ID, profile_versions[record.selected_profile])
        else:
            _fail("Legacy migration operation does not match the source identity")
        if (identity.application_id, identity.user_version) != expected_markers:
            _fail("Legacy source markers do not match the selected profile")
        if identity.fingerprint != SCHEMA_FINGERPRINTS[profile_versions[record.selected_profile]]:
            _fail("Legacy source fingerprint does not match the selected profile")
    elif record.operation == CURRENT_SCHEMA_MIGRATION:
        if (identity.kind is not SchemaIdentityKind.MARKED_HISTORICAL
                or identity.profile != "current-v3"
                or identity.user_version != 3
                or identity.application_id != APPLICATION_ID):
            _fail("Current schema migration requires the exact marked v3 source")
    elif record.operation == UNMARKED_CURRENT_ADOPTION:
        if (
            record.selected_profile != "current"
            or identity.kind is not SchemaIdentityKind.UNMARKED_CURRENT_CANDIDATE
            or identity.application_id != 0
            or identity.user_version != 0
        ):
            _fail("Current adoption operation requires an unmarked current candidate")


def validate_approval_record(
    record: MigrationApprovalRecord,
    source_path: str | os.PathLike[str],
) -> None:
    """Validate assertion/source consistency without granting execution authority.

    Success returns ``None``. The function is read-only and is not a migration
    authorization pathway; organizational trust policy is intentionally absent.
    """
    _validate_record_fields(record)
    path, initial_stat = _source_file(source_path)
    initial_binding = _stat_binding(initial_stat)
    identity_json = json.dumps(
        [str(path), int(initial_stat.st_dev), int(initial_stat.st_ino)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if record.source_file_identity != identity_json:
        _fail("Approval is bound to a different source file")

    before_hash = _sha256(path)
    if before_hash != record.source_sha256:
        _fail("Approval source hash does not match")

    connection = None
    try:
        uri = path.as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5)
        connection.execute("PRAGMA query_only = ON")
        identity = inspect_schema_identity(connection)
        _validate_operation_identity(record, identity)
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            _fail("Approval source failed SQLite integrity validation")
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            _fail("Approval source failed SQLite reference validation")
    except MigrationAuthorizationError:
        raise
    except (sqlite3.Error, OSError, ValueError, RuntimeError):
        _fail("Approval source could not be safely validated")
    finally:
        if connection is not None:
            connection.close()

    try:
        final_path, final_stat = _source_file(source_path)
    except MigrationAuthorizationError:
        raise
    if final_path != path or _stat_binding(final_stat) != initial_binding:
        _fail("Approval source changed during validation")
    if _sha256(path) != before_hash:
        _fail("Approval source changed during validation")
