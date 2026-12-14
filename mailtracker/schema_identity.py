"""Read-only SQLite schema identity inspection.

This module reports marker and structural-profile agreement only. It does not
prove database provenance, authorize legacy recovery, write markers, migrate,
or repair a schema.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import json
import sqlite3
from types import MappingProxyType
from typing import Mapping


APPLICATION_ID = 0x41564D4C
LEGACY_CORE_VERSION = 1
LEGACY_INGESTION_VERSION = 2
LEGACY_CURRENT_SCHEMA_VERSION = 3
CURRENT_SCHEMA_VERSION = 4

# Fingerprints use the same sqlite_master projection and JSON encoding as the
# existing backup verifier. The legacy hashes are from archived db.py files;
# schema v3 is retained as a historical profile; current is canonical schema v4.
LEGACY_CORE_FINGERPRINT = "50aeefbb99cb93dcd7ebf1560189afd3c2ddd0d93206d7f59e4b8171bd6cd45c"
LEGACY_INGESTION_FINGERPRINT = "500db5997474d4292d64bb0c45885b2c121c0cda23f523efb79d8a9b612c7e29"
SCHEMA_V3_FINGERPRINT = "6e5d72bf039b57bfd61efc6bdb54001573cc974a370b0bf085ab909b663757ad"
CURRENT_SCHEMA_FINGERPRINT = "3dbc460125003f5fa9e3953d2c4b7118850005eba51a731aa36d415285113c11"

SCHEMA_FINGERPRINTS: Mapping[int, str] = MappingProxyType({
    LEGACY_CORE_VERSION: LEGACY_CORE_FINGERPRINT,
    LEGACY_INGESTION_VERSION: LEGACY_INGESTION_FINGERPRINT,
    CURRENT_SCHEMA_VERSION: CURRENT_SCHEMA_FINGERPRINT,
    LEGACY_CURRENT_SCHEMA_VERSION: SCHEMA_V3_FINGERPRINT,
})
PROFILE_NAMES: Mapping[int, str] = MappingProxyType({
    LEGACY_CORE_VERSION: "legacy-core-v1",
    LEGACY_INGESTION_VERSION: "legacy-ingestion-v1",
    CURRENT_SCHEMA_VERSION: "current",
    LEGACY_CURRENT_SCHEMA_VERSION: "current-v3",
})


class SchemaIdentityKind(str, Enum):
    EMPTY = "EMPTY"
    MARKED_CURRENT = "MARKED_CURRENT"
    MARKED_HISTORICAL = "MARKED_HISTORICAL"
    UNMARKED_CURRENT_CANDIDATE = "UNMARKED_CURRENT_CANDIDATE"
    UNMARKED_LEGACY_CANDIDATE = "UNMARKED_LEGACY_CANDIDATE"
    DAMAGED_OR_MISMATCHED = "DAMAGED_OR_MISMATCHED"
    FOREIGN_APPLICATION = "FOREIGN_APPLICATION"
    UNSUPPORTED_VERSION = "UNSUPPORTED_VERSION"
    PARTIALLY_POPULATED_MARKERS = "PARTIALLY_POPULATED_MARKERS"


class SchemaIdentityError(ValueError):
    """Sanitized schema identity failure with no database values in its text."""


@dataclass(frozen=True, slots=True)
class SchemaIdentity:
    """Immutable diagnostic result; candidates are never authorization decisions."""

    application_id: int
    user_version: int
    fingerprint: str
    object_count: int
    profile: str | None
    kind: SchemaIdentityKind

    @property
    def is_empty(self) -> bool:
        return self.kind is SchemaIdentityKind.EMPTY

    @property
    def is_current(self) -> bool:
        return self.kind is SchemaIdentityKind.MARKED_CURRENT

    @property
    def is_authorized(self) -> bool:
        """Identity inspection alone never authorizes a database."""
        return False


def fingerprint_schema(connection: sqlite3.Connection) -> str:
    """Return the deterministic fingerprint used by the backup verifier."""
    try:
        objects = [tuple(row) for row in connection.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
        )]
        serialized = json.dumps(objects, ensure_ascii=False, separators=(",", ":"))
    except sqlite3.Error:
        raise SchemaIdentityError("Unable to inspect database schema") from None
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def inspect_schema_identity(connection: sqlite3.Connection) -> SchemaIdentity:
    """Read markers and schema structure without changing connection state."""
    try:
        application_row = connection.execute("PRAGMA application_id").fetchone()
        version_row = connection.execute("PRAGMA user_version").fetchone()
        object_count = connection.execute(
            "SELECT count(*) FROM sqlite_master"
        ).fetchone()[0]
        if application_row is None or version_row is None:
            raise SchemaIdentityError("Database schema identity is unavailable")
        application_id = application_row[0]
        user_version = version_row[0]
        if type(application_id) is not int or type(user_version) is not int:
            raise SchemaIdentityError("Database schema identity is malformed")
        if type(object_count) is not int or object_count < 0:
            raise SchemaIdentityError("Database schema inventory is malformed")
        fingerprint = fingerprint_schema(connection)
    except SchemaIdentityError:
        raise
    except sqlite3.Error:
        raise SchemaIdentityError("Unable to inspect database schema identity") from None

    profile = next(
        (PROFILE_NAMES[version] for version, known in SCHEMA_FINGERPRINTS.items()
         if fingerprint == known),
        None,
    )

    if application_id not in (0, APPLICATION_ID):
        kind = SchemaIdentityKind.FOREIGN_APPLICATION
    elif user_version < 0 or user_version > CURRENT_SCHEMA_VERSION:
        kind = SchemaIdentityKind.UNSUPPORTED_VERSION
    elif application_id == 0 and user_version == 0:
        if object_count == 0:
            kind = SchemaIdentityKind.EMPTY
        elif fingerprint == CURRENT_SCHEMA_FINGERPRINT:
            kind = SchemaIdentityKind.UNMARKED_CURRENT_CANDIDATE
        elif fingerprint in (LEGACY_CORE_FINGERPRINT, LEGACY_INGESTION_FINGERPRINT):
            kind = SchemaIdentityKind.UNMARKED_LEGACY_CANDIDATE
        else:
            kind = SchemaIdentityKind.DAMAGED_OR_MISMATCHED
    elif application_id == 0 or user_version == 0:
        kind = SchemaIdentityKind.PARTIALLY_POPULATED_MARKERS
    elif user_version == CURRENT_SCHEMA_VERSION:
        kind = (
            SchemaIdentityKind.MARKED_CURRENT
            if fingerprint == CURRENT_SCHEMA_FINGERPRINT
            else SchemaIdentityKind.DAMAGED_OR_MISMATCHED
        )
    elif user_version in (LEGACY_CORE_VERSION, LEGACY_INGESTION_VERSION, LEGACY_CURRENT_SCHEMA_VERSION):
        kind = (
            SchemaIdentityKind.MARKED_HISTORICAL
            if fingerprint == SCHEMA_FINGERPRINTS[user_version]
            else SchemaIdentityKind.DAMAGED_OR_MISMATCHED
        )
    else:
        kind = SchemaIdentityKind.UNSUPPORTED_VERSION

    return SchemaIdentity(
        application_id=application_id,
        user_version=user_version,
        fingerprint=fingerprint,
        object_count=object_count,
        profile=profile,
        kind=kind,
    )


def require_current_schema_identity(connection: sqlite3.Connection) -> SchemaIdentity:
    """Require both the current markers and exact current structural fingerprint."""
    identity = inspect_schema_identity(connection)
    if identity.kind is not SchemaIdentityKind.MARKED_CURRENT:
        raise SchemaIdentityError("Database is not a marked, structurally current schema")
    return identity
