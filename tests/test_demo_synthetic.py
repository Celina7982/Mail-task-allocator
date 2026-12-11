import csv
import sqlite3
import os
import subprocess
from contextlib import closing
from email.utils import getaddresses
from pathlib import Path
from types import SimpleNamespace

import yaml
import pytest

from mailtracker import __main__ as cli
from mailtracker import classifier as classifier_module
from mailtracker.config import load_staff
from mailtracker.demo import SAMPLES, _sample_messages, require_test_addresses
from mailtracker.demo_filesystem import DemoFilesystemSafety


ROOT = Path(__file__).resolve().parents[1]


def _config_file(path, database):
    config = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    config["database"] = str(database)
    config["ai"]["enabled"] = True
    target = path / "synthetic-config.yaml"
    target.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return target


def _args(config, staff, **kwargs):
    return SimpleNamespace(config=str(config), staff=str(staff), route_via_manager=False,
                           no_serve=True, **kwargs)


def _demo_web(tmp_path, monkeypatch, on_staff_change=None):
    from mailtracker import db, web
    from mailtracker.classifier import Directory
    from mailtracker.config import load_config
    from mailtracker.org import write_staff_yaml
    from werkzeug.security import generate_password_hash

    monkeypatch.setenv("TRACKER_SECRET", "synthetic-demo-session-secret-123456789")
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    database = data_dir / "demo.db"
    safety = DemoFilesystemSafety(tmp_path, tmp_path / "configured-primary.sqlite")
    safety.validate_preflight()
    staff = load_staff(ROOT / "staff.demo.example.yaml")
    staff_file = safety.staff
    write_staff_yaml(staff, staff_file)
    conn = db.connect(str(database))
    db.sync_staff(conn, staff)
    with conn:
        for member in staff:
            conn.execute("INSERT INTO users(email, password_hash) VALUES (?,?)",
                         (member.email, generate_password_hash("demo1234")))
    cfg = load_config(ROOT / "config.example.yaml")
    cfg.update(environment="demo", database=str(database), company_domain="northstar.demo.test")
    cfg["ai"]["enabled"] = False
    cfg["auth"] = {"microsoft": False, "password_login": True}
    app = web.create_app(cfg, conn, staff_file=staff_file,
                         write_path_guard=safety.validate_write_path,
                         on_staff_change=on_staff_change)
    app.testing = True
    return app.test_client(), conn, safety, staff


def test_demo_messages_and_staff_use_reserved_test_addresses():
    staff = load_staff(ROOT / "staff.demo.example.yaml")
    staff_addresses = [address for member in staff for address in (member.email, *member.aliases)]
    messages = _sample_messages([member.email for member in staff])

    assert len(messages) == len(SAMPLES) == 12
    for address in staff_addresses:
        assert address.rsplit("@", 1)[1].lower().endswith(".test")
    for _, sender, recipient, cc, _, _ in messages:
        for _, address in getaddresses([sender, recipient, cc]):
            if address:
                assert address.rsplit("@", 1)[1].lower().endswith(".test")


def test_demo_seeds_only_isolated_database_with_rules_and_no_polling(tmp_path, monkeypatch):
    staff_path = ROOT / "staff.demo.example.yaml"
    configured_database = tmp_path / "configured-primary.sqlite"
    config_path = _config_file(tmp_path, configured_database)
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    demo_database = tmp_path / "data" / "demo.db"
    demo_database.parent.mkdir()
    with closing(sqlite3.connect(demo_database)) as connection, connection:
        connection.execute("CREATE TABLE prior_independent_demo (value TEXT)")
        connection.execute("INSERT INTO prior_independent_demo VALUES ('synthetic old demo')")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-key-must-not-be-used")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "synthetic-token-must-not-be-used")

    original_builder = classifier_module.build_classifier
    builder_configs = []

    def build_offline(cfg, directory):
        builder_configs.append(cfg.copy())
        assert cfg["ai"]["enabled"] is False
        return original_builder(cfg, directory)

    def forbidden_ai(*args, **kwargs):
        raise AssertionError("Demo attempted to initialize Claude")

    def forbidden_poll(*args, **kwargs):
        raise AssertionError("Demo attempted mailbox polling")

    monkeypatch.setattr(cli, "build_classifier", build_offline)
    monkeypatch.setattr(classifier_module, "ClaudeClassifier", forbidden_ai)
    monkeypatch.setattr(cli, "poll_once", forbidden_poll)
    monkeypatch.setattr(cli, "poll_forever", forbidden_poll)

    cli.cmd_demo(_args(config_path, staff_path))

    assert demo_database.is_file()
    assert not configured_database.exists()
    assert builder_configs and builder_configs[0]["environment"] == "demo"
    assert builder_configs[0]["company_domain"] == "northstar.demo.test"
    with closing(sqlite3.connect(demo_database)) as connection, connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='prior_independent_demo'"
        ).fetchone()[0] == 0
        email_count = connection.execute("SELECT COUNT(*) FROM emails").fetchone()[0]
        task_count = connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        invalid_assignees = connection.execute(
            "SELECT COUNT(*) FROM tasks WHERE staff_email NOT LIKE '%@%.test'"
        ).fetchone()[0]
    assert email_count == len(SAMPLES)
    assert task_count > 0
    assert invalid_assignees == 0
    moved_database = tmp_path / "closed-demo-database.sqlite"
    demo_database.rename(moved_database)
    assert moved_database.is_file()


def test_demo_default_path_builds_staff_from_synthetic_organogram(tmp_path, monkeypatch):
    config_path = _config_file(tmp_path, tmp_path / "configured-primary.sqlite")
    (tmp_path / "organogram.demo.example.csv").write_bytes(
        (ROOT / "organogram.demo.example.csv").read_bytes()
    )
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "build_classifier", classifier_module.build_classifier)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-key-must-not-be-used")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "synthetic-token-must-not-be-used")

    def forbidden_external(*args, **kwargs):
        raise AssertionError("Demo attempted an external AI or mailbox operation")

    monkeypatch.setattr(classifier_module, "ClaudeClassifier", forbidden_external)
    monkeypatch.setattr(cli, "poll_once", forbidden_external)
    monkeypatch.setattr(cli, "poll_forever", forbidden_external)

    cli.cmd_demo(SimpleNamespace(config=str(config_path), staff=None, route_via_manager=True, no_serve=True))

    demo_database = tmp_path / "data" / "demo.db"
    demo_staff = load_staff(tmp_path / "data" / "demo-staff.yaml")
    assert demo_database.is_file()
    assert len(demo_staff) == 8
    assert all(person.email.rsplit("@", 1)[1].endswith(".test") for person in demo_staff)
    with sqlite3.connect(demo_database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == len(SAMPLES)


def test_demo_rejects_non_test_staff_before_database_creation(tmp_path, monkeypatch):
    staff_path = tmp_path / "unsafe-synthetic-staff.yaml"
    staff_path.write_text(yaml.safe_dump({"staff": [{
        "name": "Test Example", "email": "person@northstar.invalid", "role": "admin",
        "title": "Demo Administrator", "department": "Demo", "job_description": "Synthetic test record",
        "functions": [], "manager": None, "aliases": [],
    }]}), encoding="utf-8")
    config_path = _config_file(tmp_path, tmp_path / "configured-primary.sqlite")
    monkeypatch.setattr(cli, "ROOT", tmp_path)

    with pytest.raises(ValueError, match=r"synthetic \.test"):
        cli.cmd_demo(_args(config_path, staff_path))
    assert not (tmp_path / "data" / "demo.db").exists()


def test_demo_refuses_configured_database_collision_before_deleting(tmp_path, monkeypatch):
    demo_database = tmp_path / "data" / "demo.db"
    demo_database.parent.mkdir()
    demo_database.write_bytes(b"synthetic collision fixture")
    config_path = _config_file(tmp_path, demo_database)
    monkeypatch.setattr(cli, "ROOT", tmp_path)

    with pytest.raises(ValueError, match="configured application database"):
        cli.cmd_demo(_args(config_path, ROOT / "staff.demo.example.yaml"))
    assert demo_database.read_bytes() == b"synthetic collision fixture"


@pytest.mark.parametrize("spelling", ["dot_segments", "relative"])
def test_demo_rejects_equivalent_path_spellings(tmp_path, monkeypatch, spelling):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    demo_database = data_dir / "demo.db"
    if spelling == "dot_segments":
        configured = tmp_path / "data" / ".." / "data" / "demo.db"
    else:
        monkeypatch.chdir(tmp_path)
        configured = Path("data/../data/demo.db")

    with pytest.raises(ValueError, match="configured application database"):
        DemoFilesystemSafety(tmp_path, configured).validate_preflight()


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive path equivalence")
def test_demo_rejects_windows_case_variant_path(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    demo_database = data_dir / "demo.db"
    configured = Path(str(demo_database).replace("demo.db", "DEMO.DB"))

    with pytest.raises(ValueError, match="configured application database"):
        DemoFilesystemSafety(tmp_path, configured).validate_preflight()


def test_demo_rejects_hard_link_alias(tmp_path):
    configured = tmp_path / "configured.sqlite"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    demo_database = data_dir / "demo.db"
    configured.write_bytes(b"synthetic hard-link database")
    try:
        os.link(configured, demo_database)
    except OSError as exc:
        pytest.skip(f"Hard-link creation unsupported in this temporary directory: {exc}")

    with pytest.raises(ValueError, match="hard-link|configured application database"):
        DemoFilesystemSafety(tmp_path, configured).validate_preflight()


def test_demo_rejects_symbolic_link_alias(tmp_path):
    configured = tmp_path / "configured.sqlite"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    demo_database = data_dir / "demo.db"
    configured.write_bytes(b"synthetic symbolic-link database")
    try:
        os.symlink(configured, demo_database)
    except OSError as exc:
        pytest.skip(f"File symbolic-link creation unavailable: {exc}")

    with pytest.raises(ValueError, match="reparse point"):
        DemoFilesystemSafety(tmp_path, configured).validate_preflight()


def test_demo_rejects_directory_junction_alias_resolution(tmp_path, monkeypatch):
    configured = tmp_path / "configured.sqlite"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    safety = DemoFilesystemSafety(tmp_path, configured)
    original = safety._lstat

    class ReparseInfo:
        st_mode = 0
        st_file_attributes = safety._REPARSE

    def injected_reparse(path):
        if path == data_dir:
            return ReparseInfo()
        return original(path)

    monkeypatch.setattr(safety, "_lstat", injected_reparse)
    with pytest.raises(ValueError, match="ordinary directory"):
        safety.validate_preflight()


@pytest.mark.skipif(os.name != "nt", reason="Windows directory junction fixture")
def test_demo_rejects_real_data_directory_junction_redirect(tmp_path, monkeypatch):
    external_data = tmp_path / "redirected-data"
    external_data.mkdir()
    sentinel = external_data / "demo.db"
    sentinel.write_bytes(b"unrelated synthetic destination sentinel")
    data_dir = tmp_path / "data"
    result = subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(data_dir), str(external_data)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        pytest.skip(f"Windows directory junction creation unavailable: {result.stderr.strip() or result.stdout.strip()}")
    assert data_dir.is_junction()

    config_path = _config_file(tmp_path, tmp_path / "configured.sqlite")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli.db, "connect", lambda *_a, **_kw: pytest.fail("Database initialized"))
    with pytest.raises(ValueError, match="ordinary directory"):
        cli.cmd_demo(SimpleNamespace(config=str(config_path), staff=None,
                                     route_via_manager=False, no_serve=True))
    assert sentinel.read_bytes() == b"unrelated synthetic destination sentinel"
    assert not (external_data / "demo-staff.yaml").exists()


def test_demo_rejects_actual_dangling_symbolic_link_when_available(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    target = tmp_path / "external" / "missing-demo.db"
    link = data_dir / "demo.db"
    try:
        os.symlink(target, link)
    except OSError as exc:
        pytest.skip(f"Dangling symbolic-link creation unavailable: {exc}")
    assert link.is_symlink() and not target.exists()
    with pytest.raises(ValueError, match="reparse point"):
        DemoFilesystemSafety(tmp_path, tmp_path / "configured.sqlite").validate_preflight()
    assert link.is_symlink() and not target.exists()


def test_demo_fails_closed_when_filesystem_identity_comparison_fails(tmp_path, monkeypatch):
    configured = tmp_path / "configured.sqlite"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    demo_database = data_dir / "demo.db"
    configured.write_bytes(b"synthetic configured database")
    demo_database.write_bytes(b"synthetic demo database")

    def inaccessible_identity(*_args):
        raise OSError("synthetic identity comparison failure")

    monkeypatch.setattr(cli.os.path, "samefile", inaccessible_identity)
    with pytest.raises(ValueError, match="configured database identity"):
        DemoFilesystemSafety(tmp_path, configured).validate_preflight()


def test_demo_fails_closed_when_path_resolution_fails(tmp_path, monkeypatch):
    configured = tmp_path / "configured.sqlite"
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    demo_database = data_dir / "demo.db"
    original_resolve = Path.resolve

    def inaccessible_resolution(path, *args, **kwargs):
        if path == demo_database:
            raise OSError("synthetic path resolution failure")
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", inaccessible_resolution)
    with pytest.raises(ValueError, match="unable to resolve a filesystem path"):
        DemoFilesystemSafety(tmp_path, configured).validate_preflight()


@pytest.mark.parametrize("failure", ["identity", "resolution"])
def test_failed_isolation_check_prevents_database_init_and_preserves_files(
        tmp_path, monkeypatch, failure):
    demo_database = tmp_path / "data" / "demo.db"
    demo_database.parent.mkdir()
    demo_database.write_bytes(b"synthetic demo sentinel")
    configured_database = tmp_path / "configured.sqlite"
    configured_database.write_bytes(b"synthetic configured sentinel")
    config_path = _config_file(tmp_path, configured_database)
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    original_resolve = Path.resolve

    def failed_resolution(path, *args, **kwargs):
        if path == demo_database:
            raise OSError("synthetic path resolution failure")
        return original_resolve(path, *args, **kwargs)

    def failed_identity(*_args):
        raise OSError("synthetic identity comparison failure")

    if failure == "resolution":
        monkeypatch.setattr(Path, "resolve", failed_resolution)
    else:
        monkeypatch.setattr(cli.os.path, "samefile", failed_identity)

    def forbidden_database_init(*_args, **_kwargs):
        pytest.fail("Database initialization happened after isolation verification failed")

    monkeypatch.setattr(cli.db, "connect", forbidden_database_init)
    expected = "configured database identity" if failure == "identity" else "unable to resolve a filesystem path"
    with pytest.raises(ValueError, match=expected):
        cli.cmd_demo(SimpleNamespace(config=str(config_path), staff=None, route_via_manager=False,
                                     no_serve=True))

    assert demo_database.read_bytes() == b"synthetic demo sentinel"
    assert configured_database.read_bytes() == b"synthetic configured sentinel"
    assert not (tmp_path / "data" / "demo-staff.yaml").exists()


@pytest.mark.parametrize("address", [
    "person@northstar.demo.test,other@example.com",
    "Person <person@northstar.demo.test>",
    "person@northstar.demo.test\r\nBcc: other@example.com",
    "person@northstar.invalid",
    "@northstar.demo.test",
    "person@.test",
])
def test_synthetic_address_validation_rejects_each_malformed_or_non_test_identity(address):
    with pytest.raises(ValueError, match=r"synthetic \.test"):
        require_test_addresses([address])


def test_synthetic_address_validation_accepts_individual_test_mailboxes():
    require_test_addresses(["person+demo@northstar.demo.test", "orders@maple-client.demo.test"])


def test_demo_rejects_unsafe_database_object_type_and_preserves_contents(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    database_dir = data_dir / "demo.db"
    database_dir.mkdir()
    sentinel = database_dir / "sentinel.txt"
    sentinel.write_text("synthetic object sentinel", encoding="utf-8")

    with pytest.raises(ValueError, match="not a regular file"):
        DemoFilesystemSafety(tmp_path, tmp_path / "configured.sqlite").validate_preflight()
    assert sentinel.read_text(encoding="utf-8") == "synthetic object sentinel"


def test_demo_rejects_dangling_link_by_injected_reparse_identity(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    safety = DemoFilesystemSafety(tmp_path, tmp_path / "configured.sqlite")
    original = safety._lstat

    class DanglingLinkInfo:
        st_mode = 0
        st_file_attributes = safety._REPARSE

    def injected_dangling_link(path):
        if path == safety.database:
            return DanglingLinkInfo()
        return original(path)

    monkeypatch.setattr(safety, "_lstat", injected_dangling_link)
    with pytest.raises(ValueError, match="symbolic link or reparse point"):
        safety.validate_preflight()


def test_demo_rejects_access_denied_filesystem_identity(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    configured = tmp_path / "configured.sqlite"
    original_stat = Path.stat

    def access_denied(path, *args, **kwargs):
        if path == configured:
            raise PermissionError("synthetic access denied")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", access_denied)
    with pytest.raises(ValueError, match="unable to inspect filesystem identity"):
        DemoFilesystemSafety(tmp_path, configured).validate_preflight()


@pytest.mark.parametrize("sidecar", ["demo.db-wal", "demo.db-shm", "demo.db-journal"])
def test_demo_rejects_sqlite_sidecar_without_modifying_it(tmp_path, monkeypatch, sidecar):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    target = data_dir / sidecar
    target.write_bytes(b"synthetic sidecar sentinel")
    safety = DemoFilesystemSafety(tmp_path, tmp_path / "configured.sqlite")

    with pytest.raises(ValueError, match="sidecar exists"):
        safety.validate_preflight()
    assert target.read_bytes() == b"synthetic sidecar sentinel"


def test_demo_rejects_hard_linked_staff_output_and_preserves_sentinel(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    outside = tmp_path / "custom-staff-input.yaml"
    outside.write_text("synthetic input sentinel", encoding="utf-8")
    try:
        os.link(outside, data_dir / "demo-staff.yaml")
    except OSError as exc:
        pytest.skip(f"Hard-link creation unsupported in this temporary directory: {exc}")

    with pytest.raises(ValueError, match="hard-link aliases"):
        DemoFilesystemSafety(tmp_path, tmp_path / "configured.sqlite").validate_preflight()
    assert outside.read_text(encoding="utf-8") == "synthetic input sentinel"


def test_demo_write_guard_rejects_staff_path_outside_isolated_directory(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    safety = DemoFilesystemSafety(tmp_path, tmp_path / "configured.sqlite")
    outside = tmp_path / "original-staff.yaml"
    outside.write_text("synthetic read-only input", encoding="utf-8")

    with pytest.raises(ValueError, match="outside the isolated data directory"):
        safety.validate_write_path("staff", outside)
    assert outside.read_text(encoding="utf-8") == "synthetic read-only input"


def test_demo_second_preflight_failure_preserves_database_and_staff_sentinels(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    database = data_dir / "demo.db"
    database.write_bytes(b"synthetic database sentinel")
    staff_file = data_dir / "demo-staff.yaml"
    staff_file.write_bytes(b"synthetic staff sentinel")
    (tmp_path / "organogram.demo.example.csv").write_bytes(
        (ROOT / "organogram.demo.example.csv").read_bytes()
    )
    config_path = _config_file(tmp_path, tmp_path / "configured.sqlite")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    original = DemoFilesystemSafety.validate_preflight
    calls = [0]

    def fail_second_preflight(safety):
        calls[0] += 1
        if calls[0] == 2:
            raise ValueError("injected second validation failure")
        return original(safety)

    monkeypatch.setattr(DemoFilesystemSafety, "validate_preflight", fail_second_preflight)
    monkeypatch.setattr(cli.db, "connect", lambda *_a, **_kw: pytest.fail("Database initialized"))

    with pytest.raises(ValueError, match="second validation failure"):
        cli.cmd_demo(SimpleNamespace(config=str(config_path), staff=None,
                                     route_via_manager=False, no_serve=True))
    assert calls[0] == 2
    assert database.read_bytes() == b"synthetic database sentinel"
    assert staff_file.read_bytes() == b"synthetic staff sentinel"


def test_demo_custom_staff_is_read_only_and_dashboard_import_writes_only_managed_copy(tmp_path, monkeypatch):
    from io import BytesIO

    from csrf_helpers import csrf_post
    from mailtracker import web

    custom_staff = tmp_path / "custom-staff-input.yaml"
    custom_staff.write_bytes((ROOT / "staff.demo.example.yaml").read_bytes())
    original_input = custom_staff.read_bytes()
    organogram = ROOT / "organogram.demo.example.csv"
    config_path = _config_file(tmp_path, tmp_path / "configured.sqlite")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setenv("TRACKER_SECRET", "synthetic-demo-session-secret-123456789")

    cli.cmd_demo(_args(config_path, custom_staff))

    data_dir = tmp_path / "data"
    managed_staff = data_dir / "demo-staff.yaml"
    database = data_dir / "demo.db"
    assert custom_staff.read_bytes() == original_input
    assert managed_staff.is_file() and managed_staff.parent == data_dir
    cfg = cli.load_config(config_path)
    cfg.update(environment="demo", database=str(database), company_domain="northstar.demo.test")
    cfg["ai"]["enabled"] = False
    cfg["auth"] = {"microsoft": False, "password_login": True}
    safety = DemoFilesystemSafety(tmp_path, tmp_path / "configured-primary.sqlite")
    conn = cli.db.connect(str(database), initialize=False)
    try:
        app = web.create_app(cfg, conn, staff_file=managed_staff,
                             write_path_guard=safety.validate_write_path)
        app.testing = True
        client = app.test_client()
        admin = next(person for person in load_staff(managed_staff) if person.role == "admin")
        login = csrf_post(client, "/login", data={"email": admin.email, "password": "demo1234"})
        assert login.status_code == 302
        uploaded = organogram.read_bytes()
        preview = csrf_post(client, "/org/import",
                            data={"file": (BytesIO(uploaded), "demo-organogram.csv")})
        assert preview.status_code == 302
        pending = data_dir / "org_import_pending.json"
        assert pending.is_file()
        imported = csrf_post(client, "/org/import", data={"confirm": "1"}, follow_redirects=True)
        assert imported.status_code == 200
        assert custom_staff.read_bytes() == original_input
        assert managed_staff.is_file()
        backups = list(data_dir.glob("demo-staff.yaml.bak-*"))
        assert backups
        assert all(item.parent == data_dir and item.is_file() for item in backups)
        assert not pending.exists()
        assert not list(tmp_path.glob("custom-staff-input.yaml.bak-*"))
    finally:
        conn.close()


def test_demo_rejects_custom_staff_input_that_aliases_managed_output(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    generated = data_dir / "demo-staff.yaml"
    generated.write_bytes((ROOT / "staff.demo.example.yaml").read_bytes())
    original = generated.read_bytes()
    config_path = _config_file(tmp_path, tmp_path / "configured.sqlite")
    monkeypatch.setattr(cli, "ROOT", tmp_path)

    with pytest.raises(ValueError, match="custom staff input aliases"):
        cli.cmd_demo(_args(config_path, generated))
    assert generated.read_bytes() == original


def test_demo_request_database_guard_runs_before_sqlite_connect(tmp_path, monkeypatch):
    calls = []

    def reject(*args, **kwargs):
        calls.append((args, kwargs))
        raise ValueError("injected runtime isolation rejection")

    monkeypatch.setattr(DemoFilesystemSafety, "validate_write_path", reject)
    client, conn, _, _ = _demo_web(tmp_path, monkeypatch)
    connect_calls = []

    def forbidden_connect(*args, **kwargs):
        connect_calls.append(args)
        raise AssertionError("SQLite opened before the runtime guard")

    monkeypatch.setattr(cli.db, "connect", forbidden_connect)
    try:
        with pytest.raises(ValueError, match="runtime isolation rejection"):
            client.get("/login")
        assert calls and calls[0][0][1] == "database"
        assert not connect_calls
    finally:
        conn.close()


@pytest.mark.parametrize("failure", ["database_resolution", "sidecar_resolution", "identity",
                                     "sidecar_identity"])
def test_demo_runtime_guard_rejects_resolution_and_identity_failures(tmp_path, monkeypatch, failure):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    database = data_dir / "demo.db"
    with closing(sqlite3.connect(database)):
        pass
    configured = tmp_path / "configured.sqlite"
    with closing(sqlite3.connect(configured)):
        pass
    safety = DemoFilesystemSafety(tmp_path, configured)
    safety.validate_preflight()
    if failure == "database_resolution":
        original_resolve = safety._resolve

        def redirected(path):
            if Path(path) == safety.database:
                return tmp_path / "outside.sqlite"
            return original_resolve(path)

        monkeypatch.setattr(safety, "_resolve", redirected)
        expected = "resolves outside"
    elif failure == "sidecar_resolution":
        (data_dir / "demo.db-wal").write_bytes(b"synthetic WAL sentinel")
        original_resolve = safety._resolve

        def redirected(path):
            if Path(path) == data_dir / "demo.db-wal":
                return tmp_path / "outside-wal"
            return original_resolve(path)

        monkeypatch.setattr(safety, "_resolve", redirected)
        expected = "resolves outside"
    else:
        (data_dir / "demo.db-wal").write_bytes(b"synthetic WAL sentinel")

        if failure == "identity":
            def identity_failure(*_args, **_kwargs):
                raise PermissionError("injected identity denial")
        else:
            identity_calls = [0]

            def identity_failure(*_args, **_kwargs):
                identity_calls[0] += 1
                if identity_calls[0] == 1:
                    return False
                raise PermissionError("injected sidecar identity denial")

        monkeypatch.setattr(os.path, "samefile", identity_failure)
        expected = "compare configured database identity"
    with pytest.raises(ValueError, match=expected):
        safety.validate_write_path("database", database)


@pytest.mark.parametrize("destination", [
    "demo.db", "demo.db-wal", "demo.db-shm", "demo.db-journal", "demo-staff.yaml",
    "org_import_pending.json", "demo-staff.yaml.bak-20261210-120000",
])
def test_custom_staff_input_rejects_every_managed_output_path(tmp_path, destination):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    source = data_dir / destination
    sentinel = b"managed output sentinel"
    source.write_bytes(sentinel)
    safety = DemoFilesystemSafety(tmp_path, tmp_path / "configured.sqlite")
    with pytest.raises(ValueError, match="managed demo"):
        safety.validate_staff_input(source)
    assert source.read_bytes() == sentinel


@pytest.mark.parametrize("destination", [
    "demo.db", "demo.db-wal", "demo.db-shm", "demo.db-journal", "demo-staff.yaml",
    "org_import_pending.json", "demo-staff.yaml.bak-20261210-120000",
])
def test_custom_staff_input_rejects_hard_link_identity_with_managed_outputs(tmp_path, destination):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    managed = data_dir / destination
    managed.write_bytes(b"managed output sentinel")
    source = tmp_path / "custom-staff.yaml"
    try:
        os.link(managed, source)
    except OSError as exc:
        pytest.skip(f"Hard-link creation unavailable: {exc}")
    safety = DemoFilesystemSafety(tmp_path, tmp_path / "configured.sqlite")
    with pytest.raises(ValueError, match="hard-link aliases"):
        safety.validate_staff_input(source)
    assert managed.read_bytes() == b"managed output sentinel"
    assert source.read_bytes() == b"managed output sentinel"


def test_custom_staff_input_rejects_unverifiable_identity(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "demo.db").write_bytes(b"synthetic database")
    source = tmp_path / "custom-staff.yaml"
    source.write_bytes(b"synthetic staff input")
    safety = DemoFilesystemSafety(tmp_path, tmp_path / "configured.sqlite")

    def identity_failure(*_args, **_kwargs):
        raise PermissionError("injected identity denial")

    monkeypatch.setattr(os.path, "samefile", identity_failure)
    with pytest.raises(ValueError, match="custom staff input identity"):
        safety.validate_staff_input(source)
    assert source.read_bytes() == b"synthetic staff input"


def test_custom_staff_input_rejects_resolution_failure(tmp_path, monkeypatch):
    source = tmp_path / "custom-staff.yaml"
    source.write_bytes(b"synthetic staff input")
    safety = DemoFilesystemSafety(tmp_path, tmp_path / "configured.sqlite")
    original_resolve = Path.resolve

    def denied(path, *args, **kwargs):
        if path == source:
            raise PermissionError("injected path resolution denial")
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", denied)
    with pytest.raises(ValueError, match="resolve custom staff input"):
        safety.validate_staff_input(source)
    assert source.read_bytes() == b"synthetic staff input"


def test_custom_staff_input_rejects_resolved_output_alias(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    database = data_dir / "demo.db"
    database.write_bytes(b"synthetic database sentinel")
    source = tmp_path / "custom-staff.yaml"
    source.write_bytes(b"synthetic staff input")
    safety = DemoFilesystemSafety(tmp_path, tmp_path / "configured.sqlite")
    original_resolve = Path.resolve

    def redirected(path, *args, **kwargs):
        if path == source:
            return database
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", redirected)
    with pytest.raises(ValueError, match="resolves to a managed demo output"):
        safety.validate_staff_input(source)
    assert source.read_bytes() == b"synthetic staff input"
    assert database.read_bytes() == b"synthetic database sentinel"


def test_custom_staff_input_rejects_directory_object(tmp_path):
    source = tmp_path / "staff-input-directory"
    source.mkdir()
    safety = DemoFilesystemSafety(tmp_path, tmp_path / "configured.sqlite")
    with pytest.raises(ValueError, match="not an ordinary file"):
        safety.validate_staff_input(source)


def _login_demo_admin(client, staff):
    from csrf_helpers import csrf_post

    admin = next(member for member in staff if member.role == "admin" and member.active)
    login = csrf_post(client, "/login", data={"email": admin.email, "password": "demo1234"})
    assert login.status_code == 302
    assert client.get("/emails").status_code == 200
    return admin


def _invalid_import_rows(admin, *, email=None, aliases=""):
    rows = [{"name": admin.name, "email": admin.email, "title": admin.title,
             "department": admin.department, "manager": "", "job_description": admin.job_description,
             "functions": "; ".join(admin.functions), "aliases": "; ".join(admin.aliases),
             "role": "admin", "active": "true"},
            {"name": "Invalid Staff Example", "email": email or "valid@northstar.demo.test",
             "title": "Example Staff", "department": "Example", "manager": admin.email,
             "job_description": "Fictional test row", "functions": "example", "aliases": aliases,
             "role": "staff", "active": "true"}]
    return rows


def _csv_payload(rows):
    import csv
    from io import StringIO

    fields = ["name", "email", "title", "department", "manager", "job_description", "functions",
              "aliases", "role", "active"]
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue().encode()


def _assert_demo_validation_rejection(response, stage):
    marker = (b"Could not read the organogram: Demo data requires synthetic .test email addresses"
              if stage == "preview" else
              b"Import failed: Demo data requires synthetic .test email addresses")
    assert marker in response.data, "synthetic address validation did not reject this import"


@pytest.mark.parametrize(("stage", "field"), [
    ("preview", "email"), ("preview", "aliases"),
    ("confirm", "email"), ("confirm", "aliases"),
])
def test_demo_import_rejects_non_test_addresses_without_persistent_mutation(
        tmp_path, monkeypatch, stage, field):
    import json
    from io import BytesIO

    from csrf_helpers import csrf_post

    reloads = []
    client, conn, safety, staff = _demo_web(tmp_path, monkeypatch, on_staff_change=reloads.append)
    admin = _login_demo_admin(client, staff)
    data_dir = tmp_path / "data"
    staff_before = safety.staff.read_bytes()
    initial_rows = [tuple(row) for row in conn.execute("SELECT * FROM staff ORDER BY email")]
    rows = _invalid_import_rows(admin)
    if field == "email":
        rows[1]["email"] = "person@outside.example"
    else:
        rows[1]["aliases"] = "shared@outside.example"
    pending = data_dir / "org_import_pending.json"
    pending_sentinel = b'{"filename":"preserved","rows":[],"preview":[]}'
    existing_backup = data_dir / "demo-staff.yaml.bak-existing"
    existing_backup.write_bytes(b"pre-existing backup sentinel")
    backup_before = {path.name: path.read_bytes() for path in data_dir.glob("demo-staff.yaml.bak-*")}
    if stage == "preview":
        pending.write_bytes(pending_sentinel)
        response = csrf_post(client, "/org/import", data={"file": (BytesIO(_csv_payload(rows)), "invalid-synthetic.csv")},
                             follow_redirects=True)
    else:
        pending_payload = json.dumps({"filename": "tampered.json", "rows": rows, "preview": []}).encode()
        pending.write_bytes(pending_payload)
        response = csrf_post(client, "/org/import", data={"confirm": "1"}, follow_redirects=True)
    assert response.status_code == 200
    _assert_demo_validation_rejection(response, stage)
    assert pending.read_bytes() == (pending_sentinel if stage == "preview" else pending_payload)
    assert safety.staff.read_bytes() == staff_before
    assert [tuple(row) for row in conn.execute("SELECT * FROM staff ORDER BY email")] == initial_rows
    assert {path.name: path.read_bytes() for path in data_dir.glob("demo-staff.yaml.bak-*")} == backup_before
    assert reloads == []
    conn.close()


def test_demo_import_regression_assertion_catches_disabled_test_address_validation(
        tmp_path, monkeypatch):
    from io import BytesIO

    from csrf_helpers import csrf_post
    from mailtracker import demo

    client, conn, _, staff = _demo_web(tmp_path, monkeypatch)
    try:
        admin = _login_demo_admin(client, staff)
        rows = _invalid_import_rows(admin, email="person@outside.example")
        payload = _csv_payload(rows)
        monkeypatch.setattr(demo, "require_test_addresses", lambda _addresses: None)
        response = csrf_post(client, "/org/import", data={"file": (BytesIO(payload), "disabled.csv")},
                             follow_redirects=True)
        with pytest.raises(AssertionError, match="synthetic address validation"):
            _assert_demo_validation_rejection(response, "preview")
    finally:
        conn.close()


@pytest.mark.parametrize("stage", ["preview", "confirm"])
def test_demo_import_checks_aliases_on_rows_excluded_for_blank_primary_email(
        tmp_path, monkeypatch, stage):
    import json
    from io import BytesIO

    from csrf_helpers import csrf_post

    client, conn, safety, staff = _demo_web(tmp_path, monkeypatch)
    try:
        admin = _login_demo_admin(client, staff)
        rows = _invalid_import_rows(admin)
        rows.append({"name": "Untracked Example", "email": "", "aliases": "shared@outside.example"})
        pending = safety.pending
        staff_before = safety.staff.read_bytes()
        pending_sentinel = b'{"filename":"preserved","rows":[],"preview":[]}'
        if stage == "preview":
            pending.write_bytes(pending_sentinel)
            response = csrf_post(client, "/org/import", data={"file": (BytesIO(_csv_payload(rows)), "excluded.csv")},
                                 follow_redirects=True)
            expected_pending = pending_sentinel
        else:
            expected_pending = json.dumps({"filename": "excluded.json", "rows": rows, "preview": []}).encode()
            pending.write_bytes(expected_pending)
            response = csrf_post(client, "/org/import", data={"confirm": "1"}, follow_redirects=True)
        _assert_demo_validation_rejection(response, stage)
        assert pending.read_bytes() == expected_pending
        assert safety.staff.read_bytes() == staff_before
        assert not list((tmp_path / "data").glob("demo-staff.yaml.bak-*"))
    finally:
        conn.close()


def test_demo_import_accepts_blank_email_row_without_aliases_and_valid_synthetic_import(
        tmp_path, monkeypatch):
    import csv
    from io import BytesIO, StringIO

    from csrf_helpers import csrf_post

    client, conn, safety, staff = _demo_web(tmp_path, monkeypatch)
    try:
        admin = _login_demo_admin(client, staff)
        output = StringIO()
        writer = csv.DictWriter(output, fieldnames=["name", "email", "title", "department", "manager",
                                                    "job_description", "functions", "aliases", "role", "active"])
        writer.writeheader()
        writer.writerow({"name": admin.name, "email": admin.email, "title": admin.title,
                         "department": admin.department, "job_description": admin.job_description,
                         "functions": "; ".join(admin.functions), "role": "admin", "active": "true"})
        writer.writerow({"name": "Tracked Example", "email": "tracked@northstar.demo.test",
                         "manager": admin.email, "role": "staff", "active": "true",
                         "aliases": "shared@northstar.demo.test; second@northstar.demo.test"})
        writer.writerow({"name": "Untracked Example", "email": "", "aliases": ""})
        preview = csrf_post(client, "/org/import", data={"file": (BytesIO(output.getvalue().encode()), "valid.csv")})
        assert preview.status_code == 302
        result = csrf_post(client, "/org/import", data={"confirm": "1"}, follow_redirects=True)
        assert result.status_code == 200 and b"Organogram imported" in result.data
        assert any(member.email == "tracked@northstar.demo.test" for member in load_staff(safety.staff))
    finally:
        conn.close()


def test_demo_import_rejects_inherited_non_test_alias(tmp_path, monkeypatch):
    from io import BytesIO

    from csrf_helpers import csrf_post

    client, conn, safety, staff = _demo_web(tmp_path, monkeypatch)
    try:
        admin = _login_demo_admin(client, staff)
        original_staff = load_staff(safety.staff)
        original_admin = next(member for member in original_staff if member.email == admin.email)
        original_admin.aliases = ["inherited@outside.example"]
        from mailtracker.org import write_staff_yaml
        write_staff_yaml(original_staff, safety.staff)
        before = safety.staff.read_bytes()
        backups_before = {path.name: path.read_bytes()
                          for path in (tmp_path / "data").glob("demo-staff.yaml.bak-*")}
        upload = ("name,email,role,active\n"
                  f"{admin.name},{admin.email},admin,true\n")
        response = csrf_post(client, "/org/import", data={"file": (BytesIO(upload.encode()), "inherit.csv")},
                             follow_redirects=True)
        assert b"Could not read the organogram: Demo data requires synthetic .test email addresses" in response.data
        assert safety.staff.read_bytes() == before
        assert {path.name: path.read_bytes() for path in (tmp_path / "data").glob("demo-staff.yaml.bak-*")} == backups_before
    finally:
        conn.close()


def test_demo_template_uses_fictional_test_addresses(tmp_path, monkeypatch):
    from io import BytesIO

    from csrf_helpers import csrf_post

    client, conn, _, staff = _demo_web(tmp_path, monkeypatch)
    try:
        admin = next(person for person in staff if person.role == "admin")
        assert csrf_post(client, "/login", data={"email": admin.email, "password": "demo1234"}).status_code == 302
        response = client.get("/org/template.csv")
        assert response.status_code == 200
        content = response.get_data(as_text=True)
        rows = list(csv.DictReader(content.splitlines()))
        assert rows and all(row["email"].endswith(".test") for row in rows)
        assert all(not row["aliases"] or all(alias.strip().endswith(".test")
                                                  for alias in row["aliases"].replace(",", ";").split(";"))
                   for row in rows)
        assert all(row["name"] in {"Alex Example", "Blair Example"} for row in rows)
        assert "@avemel.com" not in content
        preview = csrf_post(client, "/org/import",
                            data={"file": (BytesIO(content.encode()), "demo-template.csv")})
        assert preview.status_code == 302
        imported = csrf_post(client, "/org/import", data={"confirm": "1"}, follow_redirects=True)
        assert imported.status_code == 200 and b"Organogram imported" in imported.data
    finally:
        conn.close()
