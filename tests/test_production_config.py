"""Production configuration and session policy, without external services."""
from copy import deepcopy
import re
import sys
from types import SimpleNamespace

import pytest
import yaml
from itsdangerous.timed import TimestampSigner
from werkzeug.security import generate_password_hash

from mailtracker import db
from mailtracker import __main__ as cli
from mailtracker.classifier import Directory
from mailtracker.config import ConfigurationError, Staff, load_config, validate_web_config
from mailtracker.observability import WorkerHealth
from mailtracker.web import create_app


KEY = "a83e5b70f1d694c20e7ab6938f1c0d45f9b2c67d4a105e83b6d9f240c8e7531a"
ORIGIN = "https://tracker.example.test"


@pytest.fixture
def production(tmp_path, monkeypatch):
    cfg = load_config(tmp_path / "absent.yaml")
    cfg["environment"] = "production"
    cfg["database"] = str(tmp_path / "production-test.db")
    cfg["logging"]["directory"] = str(tmp_path / "logs")
    cfg["auth"] = {"microsoft": False, "password_login": True}
    cfg["dashboard"].update(public_url=ORIGIN, behind_proxy=True, trusted_proxy="127.0.0.1",
                            secret_key_env="M1_TEST_KEY",
                            session_lifetime_minutes=5)
    monkeypatch.setenv("M1_TEST_KEY", KEY)
    cfg["health"]["token_env"] = "M1_TEST_HEALTH_TOKEN"
    monkeypatch.setenv("M1_TEST_HEALTH_TOKEN", KEY[::-1])
    conn = db.connect(cfg["database"])
    db.sync_staff(conn, [Staff(name="Admin", email="admin@example.test", role="admin")])
    with conn:
        conn.execute("INSERT INTO users VALUES (?,?)", ("admin@example.test", generate_password_hash("test-password")))
    yield cfg, conn
    conn.close()


def sign_in(app):
    client = app.test_client()
    page = client.get("/login", base_url=ORIGIN)
    token = re.search(rb'name="csrf_token" value="([^"]+)"', page.data).group(1).decode()
    response = client.post("/login", base_url=ORIGIN, headers={"Referer": ORIGIN + "/login"},
                           data={"email": "admin@example.test", "password": "test-password", "csrf_token": token})
    assert response.status_code == 302
    return client, response


@pytest.mark.parametrize("key", [None, "", "short", "x" * 64, "change-me-" * 8,
                                  "0123456789abcdef" * 4, "your-session-key-" * 4,
                                  "default-" + KEY, KEY + " "])
def test_production_rejects_missing_default_or_weak_keys(production, monkeypatch, key):
    cfg, _ = production
    if key is None:
        monkeypatch.delenv("M1_TEST_KEY")
    else:
        monkeypatch.setenv("M1_TEST_KEY", key)
    with pytest.raises(ConfigurationError, match="SECRET_KEY") as caught:
        create_app(cfg, None)
    if key and len(key) >= 32:
        assert key not in str(caught.value)


@pytest.mark.parametrize("url", ["", "http://tracker.example.test", "//tracker.example.test",
                                  "https://user:password@tracker.example.test", ORIGIN + "/path",
                                  ORIGIN + "?value=private", ORIGIN + "#fragment", 123])
def test_production_requires_https_origin(production, url):
    cfg, _ = production
    cfg["dashboard"]["public_url"] = url
    with pytest.raises(ConfigurationError, match="HTTPS dashboard.public_url"):
        validate_web_config(cfg)


@pytest.mark.parametrize("minutes", [0, -1, 1441, "480", True, None])
def test_session_lifetime_is_bounded(production, minutes):
    cfg, _ = production
    cfg["dashboard"]["session_lifetime_minutes"] = minutes
    with pytest.raises(ConfigurationError, match="session_lifetime_minutes"):
        validate_web_config(cfg)


def microsoft(cfg, monkeypatch):
    cfg["auth"] = {"microsoft": True, "password_login": False}
    cfg["graph"].update(tenant_id="11111111-2222-3333-4444-555555555555",
                         client_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", client_secret_env="M1_GRAPH_CREDENTIAL")
    monkeypatch.setenv("M1_GRAPH_CREDENTIAL", KEY[::-1])


@pytest.mark.parametrize("missing", ["tenant_id", "client_id", "client_secret"])
def test_incomplete_required_microsoft_never_falls_back(production, monkeypatch, missing):
    cfg, _ = production
    microsoft(cfg, monkeypatch)
    if missing == "client_secret":
        monkeypatch.delenv("M1_GRAPH_CREDENTIAL")
    else:
        cfg["graph"][missing] = ""
    with pytest.raises(ConfigurationError):
        create_app(cfg, None)
    assert cfg["auth"]["password_login"] is False


def test_valid_microsoft_keeps_passwords_disabled(production, monkeypatch):
    cfg, conn = production
    microsoft(cfg, monkeypatch)
    app = create_app(cfg, conn)
    assert app.jinja_env.globals["ms_login"] is True
    assert app.jinja_env.globals["password_login"] is False
    assert b'name="password"' not in app.test_client().get("/login", base_url=ORIGIN).data


def test_production_requires_proxy_and_explicit_login_selection(production):
    cfg, _ = production
    cfg["dashboard"]["behind_proxy"] = False
    cfg["dashboard"]["host"] = "0.0.0.0"
    with pytest.raises(ConfigurationError, match="behind_proxy"):
        validate_web_config(cfg)
    cfg["dashboard"]["behind_proxy"] = True
    cfg["auth"] = {"microsoft": False, "password_login": False}
    with pytest.raises(ConfigurationError, match="explicitly enable"):
        validate_web_config(cfg)
    cfg["auth"]["password_login"] = "false"
    with pytest.raises(ConfigurationError, match="YAML booleans"):
        validate_web_config(cfg)


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_production_allows_proxy_disabled_only_for_loopback(production, host):
    cfg, _ = production
    cfg["dashboard"].update(host=host, behind_proxy=False)
    validate_web_config(cfg)


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.10", "not-an-address"])
def test_production_rejects_proxy_disabled_for_non_loopback(production, host):
    cfg, _ = production
    cfg["dashboard"].update(host=host, behind_proxy=False)
    with pytest.raises(ConfigurationError, match="loopback"):
        validate_web_config(cfg)


@pytest.mark.parametrize("proxy", [None, "", "0.0.0.0", "::", "not-an-address", "224.0.0.1"])
def test_production_rejects_invalid_trusted_proxy(production, proxy):
    cfg, _ = production
    cfg["dashboard"]["trusted_proxy"] = proxy
    with pytest.raises(ConfigurationError, match="trusted_proxy"):
        validate_web_config(cfg)


def test_production_file_does_not_inherit_development_password_default(tmp_path):
    path = tmp_path / "production.yaml"
    path.write_text("environment: production\n")
    cfg = load_config(path)
    assert cfg["auth"] == {"microsoft": False, "password_login": False}
    with pytest.raises(ConfigurationError, match="explicitly enable"):
        validate_web_config(cfg)


@pytest.mark.parametrize("text", ["- not-a-mapping\n", "auth: null\n", "dashboard: invalid\n", "graph: []\n"])
def test_malformed_sections_have_safe_field_diagnostics(tmp_path, text):
    path = tmp_path / "malformed.yaml"
    path.write_text(text)
    with pytest.raises(ConfigurationError, match="mapping"):
        load_config(path)


@pytest.mark.parametrize("field", ["tenant_id", "client_id"])
def test_production_rejects_placeholder_identity_guids(production, monkeypatch, field):
    cfg, _ = production
    microsoft(cfg, monkeypatch)
    cfg["graph"][field] = "00000000-0000-0000-0000-000000000000"
    with pytest.raises(ConfigurationError, match="GUID"):
        validate_web_config(cfg)


def test_secure_session_survives_application_restart(production):
    cfg, conn = production
    app = create_app(cfg, conn)
    client, response = sign_in(app)
    cookie = response.headers["Set-Cookie"]
    assert all(flag in cookie for flag in ("Secure", "HttpOnly", "SameSite=Lax", "Expires="))
    assert app.config["PERMANENT_SESSION_LIFETIME"].total_seconds() == 300
    with client.session_transaction(base_url=ORIGIN) as session:
        assert session.permanent is True
    restarted = create_app(deepcopy(cfg), conn)
    second = restarted.test_client()
    second.set_cookie("session", client.get_cookie("session", domain="tracker.example.test").value,
                      domain="tracker.example.test")
    assert second.get("/org", base_url=ORIGIN).status_code == 200
    assert restarted.config["SECRET_KEY"] == app.config["SECRET_KEY"] == KEY


def test_idle_session_expires_and_activity_refreshes(production, monkeypatch):
    cfg, conn = production
    cfg["dashboard"]["session_lifetime_minutes"] = 1
    clock = [1_800_000_000]
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: clock[0])
    client, _ = sign_in(create_app(cfg, conn))
    clock[0] += 40
    assert client.get("/org", base_url=ORIGIN).status_code == 200
    clock[0] += 40
    assert client.get("/org", base_url=ORIGIN).status_code == 200
    clock[0] += 61
    response = client.get("/org", base_url=ORIGIN)
    assert response.status_code == 302 and "/login" in response.headers["Location"]


def test_development_is_explicit_and_can_use_local_ephemeral_key(tmp_path, monkeypatch):
    monkeypatch.delenv("TRACKER_SECRET", raising=False)
    cfg = load_config(tmp_path / "absent.yaml")
    settings = validate_web_config(cfg)
    assert settings["secret_key"]
    assert settings["secure_cookie"] is False
    with pytest.raises(ConfigurationError, match="environment: production"):
        validate_web_config(cfg, production=True)
    cfg["auth"] = {"microsoft": True, "password_login": False}
    cfg["graph"].update(tenant_id="11111111-2222-3333-4444-555555555555", client_id="")
    with pytest.raises(ConfigurationError, match="client_id"):
        validate_web_config(cfg, production=False)


def test_config_objects_do_not_share_auth_or_dashboard_defaults(tmp_path):
    first = load_config(tmp_path / "absent.yaml")
    first["auth"]["password_login"] = False
    first["dashboard"]["secret_key_env"] = "other"
    second = load_config(tmp_path / "absent.yaml")
    assert second["auth"]["password_login"] is True
    assert second["dashboard"]["secret_key_env"] == "TRACKER_SECRET"


def test_bad_production_cli_fails_before_database_access(production, monkeypatch):
    cfg, _ = production
    monkeypatch.setenv("M1_TEST_KEY", "private-but-insecure-test-value")
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    monkeypatch.setattr(cli.db, "connect", lambda *a, **kw: pytest.fail("database opened before validation"))
    monkeypatch.setattr(cli, "load_staff", lambda *a: pytest.fail("staff loaded before validation"))
    monkeypatch.setitem(sys.modules, "waitress", SimpleNamespace(serve=lambda *a, **kw: pytest.fail("server started")))
    with pytest.raises(SystemExit, match="Configuration error:.*SECRET_KEY") as caught:
        cli.main(["serve", "--no-poll"])
    assert "private-but-insecure-test-value" not in str(caught.value)


def test_valid_production_cli_uses_specific_lan_bind_and_tbs_proxy(production, monkeypatch):
    cfg, conn = production
    cfg["dashboard"].update(host="10.0.0.159", trusted_proxy="10.0.0.9", behind_proxy=True)
    called = []
    monkeypatch.setattr(cli, "_setup", lambda args: (cfg, conn, Directory([])))
    monkeypatch.setattr(cli, "build_classifier", lambda *args: object())

    def serve(app, **options):
        assert app.config["SESSION_COOKIE_SECURE"] is True
        assert app.config["SECRET_KEY"] == KEY
        assert options["host"] == "10.0.0.159"
        assert options["trusted_proxy"] == "10.0.0.9"
        assert options["clear_untrusted_proxy_headers"] is True
        assert options["trusted_proxy_count"] == 1
        called.append(True)

    monkeypatch.setitem(sys.modules, "waitress", SimpleNamespace(serve=serve))
    cli.main(["serve", "--no-poll"])
    assert called == [True]


def test_demo_overrides_production_auth_and_uses_local_policy(production, tmp_path, monkeypatch):
    from mailtracker import demo, web
    from mailtracker.config import ROOT

    cfg, _ = production
    cfg["auth"] = {"microsoft": True, "password_login": False}
    config = tmp_path / "demo-input.yaml"
    config.write_text(yaml.safe_dump(cfg))
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "build_classifier", lambda *args: object())
    monkeypatch.setattr(demo, "seed", lambda *args: None)
    captured = []

    def app(demo_cfg, connection, **kwargs):
        assert demo_cfg["environment"] == "demo"
        assert demo_cfg["auth"] == {"microsoft": False, "password_login": True}
        assert demo_cfg["database"] != cfg["database"]
        assert demo_cfg["dashboard"]["public_url"] == ""
        connection.close()
        return SimpleNamespace(run=lambda **options: captured.append(options))

    monkeypatch.setattr(web, "create_app", app)
    cli.cmd_demo(SimpleNamespace(config=str(config), staff=str(ROOT / "staff.demo.example.yaml"),
                                 route_via_manager=False, no_serve=False))
    assert captured[0]["host"] == "127.0.0.1"


@pytest.mark.parametrize("source_mode,target_mode", [
    ("development", "production"), ("demo", "production"),
    ("production", "development"), ("production", "demo"),
    ("development", "demo"), ("demo", "development"),
])
def test_authenticated_admin_cookie_cannot_cross_environment(production, tmp_path, source_mode, target_mode):
    cfg, source_conn = production
    source_cfg = deepcopy(cfg)
    source_cfg["environment"] = source_mode
    target_cfg = deepcopy(cfg)
    target_cfg["environment"] = target_mode
    target_cfg["database"] = str(tmp_path / "target.db")
    target_conn = db.connect(target_cfg["database"])
    try:
        source_conn.backup(target_conn)
        source = create_app(source_cfg, source_conn)
        target = create_app(target_cfg, target_conn)
        # Same key, cookie name, origin, identities and cookie flags: only signing differs.
        assert source.secret_key == target.secret_key == KEY
        for setting in ("SESSION_COOKIE_NAME", "SESSION_COOKIE_SECURE", "SESSION_COOKIE_HTTPONLY", "SESSION_COOKIE_SAMESITE"):
            assert source.config[setting] == target.config[setting]
        local, _ = sign_in(source)
        assert local.get("/org", base_url=ORIGIN).status_code == 200
        with local.session_transaction(base_url=ORIGIN) as session:
            assert session["user"] == "admin@example.test"
        cookie = local.get_cookie("session", domain="tracker.example.test").value
        remote = target.test_client()
        remote.set_cookie("session", cookie, domain="tracker.example.test")
        response = remote.get("/org", base_url=ORIGIN)
        assert response.status_code == 302 and "/login" in response.headers["Location"]
        with remote.session_transaction(base_url=ORIGIN) as session:
            assert "user" not in session
        assert local.get("/org", base_url=ORIGIN).status_code == 200
        valid_target, _ = sign_in(target)
        assert valid_target.get("/org", base_url=ORIGIN).status_code == 200
    finally:
        target_conn.close()


def test_development_override_does_not_use_production_signing_namespace(production):
    cfg, conn = production
    production_app = create_app(cfg, conn)
    development_app = create_app(cfg, conn, production=False)
    assert production_app.session_interface.salt == "avemel-session-v1:production"
    assert development_app.session_interface.salt == "avemel-session-v1:development"
    # A later app must never mutate the interface used by an earlier app.
    assert production_app.session_interface is not development_app.session_interface
    local, _ = sign_in(development_app)
    remote = production_app.test_client()
    remote.set_cookie("session", local.get_cookie("session", domain="tracker.example.test").value,
                      domain="tracker.example.test")
    assert remote.get("/org", base_url=ORIGIN).status_code == 302


@pytest.mark.parametrize("custom_env", [False, True], ids=["default-variable", "configured-variable"])
@pytest.mark.parametrize("case", ["missing", "empty", "short", "repeated", "whitespace", "non-ascii"])
def test_production_requires_valid_monitoring_credential(production, monkeypatch, custom_env, case):
    cfg, _ = production
    name = "M1_TEST_HEALTH_TOKEN" if custom_env else "TRACKER_HEALTH_TOKEN"
    cfg["health"]["token_env"] = name
    values = {"empty": "", "short": "too-short", "repeated": "x" * 64,
              "whitespace": KEY + " ", "non-ascii": KEY + "\u00e9"}
    value = values.get(case)
    if case == "missing":
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, value)
    with pytest.raises(ConfigurationError, match="TRACKER_HEALTH_TOKEN") as caught:
        create_app(cfg, None)
    if value:
        assert value not in str(caught.value)


@pytest.mark.parametrize("value", [None, "", "too-short"], ids=["missing", "empty", "invalid"])
def test_missing_or_invalid_production_monitor_key_fails_before_database_or_worker(production, monkeypatch, value):
    cfg, _ = production
    cfg["health"]["token_env"] = "TRACKER_HEALTH_TOKEN"
    if value is None:
        monkeypatch.delenv("TRACKER_HEALTH_TOKEN", raising=False)
    else:
        monkeypatch.setenv("TRACKER_HEALTH_TOKEN", value)
    monkeypatch.setattr(cli, "load_config", lambda path: cfg)
    monkeypatch.setattr(cli.db, "connect", lambda *a, **kw: pytest.fail("database opened before monitoring validation"))
    monkeypatch.setattr(cli, "load_staff", lambda *a: pytest.fail("staff loaded before monitoring validation"))
    monkeypatch.setattr(cli.threading, "Thread", lambda *a, **kw: pytest.fail("worker started"))
    monkeypatch.setitem(sys.modules, "waitress", SimpleNamespace(serve=lambda *a, **kw: pytest.fail("server started")))
    with pytest.raises(SystemExit, match="Configuration error:.*TRACKER_HEALTH_TOKEN") as caught:
        cli.main(["serve", "--no-poll"])
    if value:
        assert value not in str(caught.value)


def test_default_production_monitor_key_preserves_bearer_authentication(production, monkeypatch):
    cfg, conn = production
    cfg["health"]["token_env"] = "TRACKER_HEALTH_TOKEN"
    monitor_key = KEY[::-1]
    monkeypatch.setenv("TRACKER_HEALTH_TOKEN", monitor_key)
    health = WorkerHealth(enabled=True)
    health.begin()
    health.complete()
    app = create_app(cfg, conn, health=health)
    client = app.test_client()
    assert client.get("/health", base_url=ORIGIN).status_code == 401
    response = client.get("/health", base_url=ORIGIN, headers={"Authorization": f"Bearer {monitor_key}"})
    assert response.status_code == 200 and response.json["worker"]["status"] == "running"
    assert monitor_key not in response.get_data(as_text=True)


@pytest.mark.parametrize("mode", ["development", "demo"])
def test_nonproduction_still_starts_without_monitoring_key(production, monkeypatch, mode):
    cfg, conn = production
    cfg["environment"] = mode
    monkeypatch.delenv("M1_TEST_HEALTH_TOKEN")
    app = create_app(cfg, conn)
    response = app.test_client().get("/health", base_url=ORIGIN)
    assert response.status_code == 401 and response.json == {"error": "Unauthorized"}
