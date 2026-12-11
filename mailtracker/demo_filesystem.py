"""Filesystem checks for the isolated demo's persistent outputs."""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path


class DemoFilesystemSafety:
    """Confine demo outputs to one ordinary directory and reject unsafe entries.

    These path checks reduce accidental aliasing and redirection. They cannot pin
    filesystem identity against a concurrent actor between a check and an open.
    """

    _REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    _BACKUP_NAME = re.compile(r"demo-staff\.yaml\.bak-\d{8}-\d{6}\Z")
    _SIDECARS = ("demo.db-wal", "demo.db-shm", "demo.db-journal")

    def __init__(self, root: str | os.PathLike, configured_database: str | os.PathLike):
        try:
            self.root = Path(root).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            self._reject("unable to resolve the development root")
        self.data_dir = self.root / "data"
        self.database = self.data_dir / "demo.db"
        self.staff = self.data_dir / "demo-staff.yaml"
        self.pending = self.data_dir / "org_import_pending.json"
        self.configured_database = Path(configured_database)
        self._root_identity: tuple[int, int] | None = None
        self._data_identity: tuple[int, int] | None = None

    @staticmethod
    def _reject(reason: str):
        raise ValueError(f"Demo filesystem safety check failed: {reason}")

    @classmethod
    def _is_reparse(cls, info) -> bool:
        attributes = getattr(info, "st_file_attributes", 0)
        return stat.S_ISLNK(info.st_mode) or bool(attributes & cls._REPARSE)

    @staticmethod
    def _key(path: Path) -> str:
        return os.path.normcase(os.path.normpath(str(path)))

    @classmethod
    def _resolve(cls, path: Path) -> Path:
        try:
            return path.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            cls._reject("unable to resolve a filesystem path")

    @classmethod
    def _lstat(cls, path: Path):
        try:
            return path.lstat()
        except FileNotFoundError:
            return None
        except (OSError, RuntimeError, ValueError):
            cls._reject("unable to inspect a filesystem entry")

    @classmethod
    def _stat(cls, path: Path):
        try:
            return path.stat()
        except FileNotFoundError:
            return None
        except (OSError, RuntimeError, ValueError):
            cls._reject("unable to inspect filesystem identity")

    def _identity(self, info) -> tuple[int, int]:
        return info.st_dev, info.st_ino

    def validate_data_directory(self, *, allow_missing: bool = False) -> bool:
        root_info = self._lstat(self.root)
        if (root_info is None or self._is_reparse(root_info)
                or not stat.S_ISDIR(root_info.st_mode)):
            self._reject("development root is not an ordinary directory")
        root_identity = self._identity(root_info)
        if self._root_identity is not None and root_identity != self._root_identity:
            self._reject("development root identity changed")
        if self._root_identity is None:
            self._root_identity = root_identity

        data_info = self._lstat(self.data_dir)
        if data_info is None:
            if self._data_identity is not None or not allow_missing:
                self._reject("demo data directory is missing")
            return False
        if self._is_reparse(data_info) or not stat.S_ISDIR(data_info.st_mode):
            self._reject("demo data path is not an ordinary directory")
        data_identity = self._identity(data_info)
        if self._data_identity is not None and data_identity != self._data_identity:
            self._reject("demo data directory identity changed")
        if self._data_identity is None:
            self._data_identity = data_identity

        resolved_root = self._resolve(self.root)
        resolved_data = self._resolve(self.data_dir)
        expected_data = resolved_root / "data"
        if self._key(resolved_data) != self._key(expected_data):
            self._reject("demo data directory resolves outside the development root")

        try:
            with os.scandir(self.data_dir) as entries:
                for entry in entries:
                    try:
                        child_info = entry.stat(follow_symlinks=False)
                    except (OSError, RuntimeError, ValueError):
                        self._reject("unable to inspect a demo data directory entry")
                    if self._is_reparse(child_info):
                        self._reject("unexpected reparse point in demo data directory")
        except ValueError:
            raise
        except OSError:
            self._reject("unable to inspect demo data directory")
        return True

    def ensure_data_directory(self) -> None:
        if not self.validate_data_directory(allow_missing=True):
            try:
                self.data_dir.mkdir()
            except FileExistsError:
                pass
            except OSError:
                self._reject("unable to create demo data directory")
        self.validate_data_directory()

    def validate_preflight(self) -> None:
        """Check confinement and every known output before creating or deleting files."""
        data_exists = self.validate_data_directory(allow_missing=True)
        if not data_exists:
            for target in (self.database, self.staff, self.pending,
                           *(self.data_dir / name for name in self._SIDECARS)):
                self._reject_configured_database_alias(target)
            return
        self.validate_startup_destinations()

    def _allowed_path(self, kind: str, path: str | os.PathLike) -> Path:
        target = Path(os.path.abspath(os.fspath(path)))
        if self._key(target.parent) != self._key(self.data_dir):
            self._reject("demo output is outside the isolated data directory")
        name = target.name
        allowed = (
            (kind == "database" and name == "demo.db")
            or (kind == "staff" and (name == "demo-staff.yaml" or self._BACKUP_NAME.fullmatch(name)))
            or (kind == "pending" and name == "org_import_pending.json")
            or (kind == "sidecar" and name in self._SIDECARS)
        )
        if not allowed:
            self._reject("unexpected demo output path")
        return target

    def validate_path(self, kind: str, path: str | os.PathLike, *,
                      allow_existing: bool = True, must_exist: bool = False) -> bool:
        self.validate_data_directory()
        target = self._allowed_path(kind, path)
        self._reject_configured_database_alias(target)
        info = self._lstat(target)
        if info is None:
            if must_exist:
                self._reject("required demo output is missing")
            return False
        if not allow_existing:
            self._reject("demo output already exists")
        if self._is_reparse(info):
            self._reject("demo output is a symbolic link or reparse point")
        if not stat.S_ISREG(info.st_mode):
            self._reject("demo output is not a regular file")
        if info.st_nlink != 1:
            self._reject("demo output has hard-link aliases")

        resolved = self._resolve(target)
        expected = self._resolve(self.data_dir) / target.name
        if self._key(resolved) != self._key(expected):
            self._reject("demo output resolves outside the isolated data directory")
        return True

    def _reject_configured_database_alias(self, target: Path) -> None:
        configured_resolved = self._resolve(self.configured_database)
        target_resolved = self._resolve(target)
        if self._key(configured_resolved) == self._key(target_resolved):
            self._reject("demo output conflicts with the configured application database")
        configured_info = self._stat(self.configured_database)
        target_info = self._stat(target)
        if configured_info is not None and target_info is not None:
            try:
                aliases = os.path.samefile(self.configured_database, target)
            except (OSError, RuntimeError, ValueError):
                self._reject("unable to compare configured database identity")
            if aliases:
                self._reject("demo output conflicts with the configured application database")

    def validate_startup_destinations(self) -> None:
        self.validate_data_directory()
        self.validate_path("database", self.database)
        self.validate_path("staff", self.staff)
        self.validate_path("pending", self.pending)
        for sidecar in self._SIDECARS:
            if self.validate_path("sidecar", self.data_dir / sidecar):
                self._reject("unexpected SQLite sidecar exists")
        with os.scandir(self.data_dir) as entries:
            for entry in entries:
                if self._BACKUP_NAME.fullmatch(entry.name):
                    self.validate_path("staff", self.data_dir / entry.name)

    def validate_runtime_database(self) -> None:
        self.validate_path("database", self.database, must_exist=True)
        for sidecar in self._SIDECARS:
            self.validate_path("sidecar", self.data_dir / sidecar)

    def validate_staff_input(self, input_path: str | os.PathLike) -> None:
        data_exists = self.validate_data_directory(allow_missing=True)
        source = Path(os.path.abspath(os.fspath(input_path)))
        source_info = self._lstat(source)
        if source_info is None:
            self._reject("custom staff input is missing")
        if self._is_reparse(source_info) or not stat.S_ISREG(source_info.st_mode):
            self._reject("custom staff input is not an ordinary file")
        if source_info.st_nlink != 1:
            self._reject("custom staff input has hard-link aliases")
        try:
            source_resolved = source.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            self._reject("unable to resolve custom staff input")

        targets = [self.database, self.staff, self.pending,
                   *(self.data_dir / name for name in self._SIDECARS)]
        if (self._key(source_resolved.parent) == self._key(self._resolve(self.data_dir))
                and self._BACKUP_NAME.fullmatch(source_resolved.name)):
            self._reject("custom staff input collides with a managed demo backup destination")
        if data_exists:
            try:
                with os.scandir(self.data_dir) as entries:
                    targets.extend(self.data_dir / entry.name for entry in entries
                                   if self._BACKUP_NAME.fullmatch(entry.name))
            except OSError:
                self._reject("unable to inspect managed demo backup destinations")

        for target in targets:
            target_path = Path(os.path.abspath(os.fspath(target)))
            if self._key(source) == self._key(target_path):
                self._reject("custom staff input aliases a managed demo output")
            if self._key(source_resolved) == self._key(self._resolve(target_path)):
                self._reject("custom staff input resolves to a managed demo output")
            target_info = self._lstat(target_path)
            if target_info is None:
                continue
            if self._is_reparse(target_info) or not stat.S_ISREG(target_info.st_mode):
                self._reject("managed demo output has an unsafe filesystem type")
            if target_info.st_nlink != 1:
                self._reject("managed demo output has hard-link aliases")
            try:
                aliases = os.path.samefile(source, target_path)
            except (OSError, RuntimeError, ValueError):
                self._reject("unable to compare custom staff input identity")
            if aliases:
                self._reject("custom staff input aliases a managed demo output")

    def validate_write_path(self, kind: str, path: str | os.PathLike, *,
                            allow_existing: bool = True) -> None:
        if kind == "database":
            if self._key(Path(os.path.abspath(os.fspath(path)))) != self._key(self.database):
                self._reject("unexpected demo database path")
            self.validate_runtime_database()
        else:
            self.validate_path(kind, path, allow_existing=allow_existing)
