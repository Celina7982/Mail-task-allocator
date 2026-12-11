"""Production startup checks without servers, services or network access."""
import sqlite3
import sys
from copy import deepcopy
from types import SimpleNamespace

import pytest
from flask import Flask, request

from mailtracker import db
from mailtracker import __main__ as cli
from mailtracker.classifier import Directory
from mailtracker.config import load_config


@pytest.fixture
def hosting(tmp_path, monkeypatch):
    cfg = deepcopy(load_config(tmp_path / "absent.yaml"))
    cfg["database"] = str(tmp_path / "hosting.db")
    cfg["logging"]["directory"] = str(tmp_path / "logs")
    conn = db.connect(cfg["database"])
    monkeypatch.setattr(cli, "_setup", lambda args: (cfg, conn, Directory([])))
    monkeypatch.setattr(cli, "build_classifier", lambda *args: object())
    monkeypatch.setattr(cli.threading, "Thread", lambda *args, **kwargs: pytest.fail("unexpected polling thread"))
    monkeypatch.setattr(Flask, "run", lambda *args, **kwargs: pytest.fail("production used Flask development server"))
    yield cfg, conn
    conn.close()


def args():
    return SimpleNamespace(config=None, staff=None, no_poll=True, development=True)


def test_missing_waitress_fails_before_setup_or_worker(monkeypatch):
    monkeypatch.setitem(sys.modules, "waitress", None)
    monkeypatch.setattr(cli, "_setup", lambda args: pytest.fail("database setup before dependency check"))
    monkeypatch.setattr(cli.threading, "Thread", lambda *a, **kw: pytest.fail("polling started"))
    monkeypatch.setattr(Flask, "run", lambda *a, **kw: pytest.fail("development fallback"))
    with pytest.raises(SystemExit, match="Production serve requires Waitress.*requirements.txt"):
        cli.cmd_serve(args())


@pytest.mark.parametrize("configured,expected", [(None, "127.0.0.1"), ("127.0.0.1", "127.0.0.1"),
                                               ("localhost", "127.0.0.1"), ("::1", "::1")])
def test_serve_binds_only_loopback_without_polling(hosting, monkeypatch, configured, expected):
    cfg, conn = hosting
    if configured is not None:
        cfg["dashboard"]["host"] = configured
    called = []

    def serve(app, **options):
        called.append(options)
        assert options == {"host": expected, "port": 5000, "clear_untrusted_proxy_headers": True}
        assert app.test_client().get("/login").status_code == 200
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")

    monkeypatch.setitem(sys.modules, "waitress", SimpleNamespace(serve=serve))
    cli.cmd_serve(args())
    assert len(called) == 1


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20", "tracker.avemel.com", ""])
def test_nonloopback_bind_fails_and_closes_setup(hosting, monkeypatch, host):
    cfg, conn = hosting
    cfg["dashboard"]["host"] = host
    monkeypatch.setitem(sys.modules, "waitress", SimpleNamespace(serve=lambda *a, **kw: pytest.fail("unsafe bind")))
    with pytest.raises(SystemExit, match="loopback dashboard.host"):
        cli.cmd_serve(args())
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_one_local_proxy_hop_is_explicitly_trusted(hosting, monkeypatch, host):
    cfg, _ = hosting
    cfg["dashboard"].update(host=host, behind_proxy=True, trusted_proxy=host, public_url="https://tracker.avemel.com")
    called = []

    def serve(app, **options):
        called.append(options)
        assert options["host"] == host
        assert options["trusted_proxy"] == host
        assert options["trusted_proxy_count"] == 1
        assert options["trusted_proxy_headers"] == {"x-forwarded-for", "x-forwarded-proto", "x-forwarded-host"}
        assert options["clear_untrusted_proxy_headers"] is True

        @app.get("/_hosting_test")
        def capture():
            return {"scheme": request.scheme, "host": request.host, "client": request.remote_addr}

        # Feed the headers Caddy sends through the existing Flask proxy middleware.
        response = app.test_client().get("/_hosting_test", headers={
            "X-Forwarded-Proto": "https", "X-Forwarded-Host": "tracker.avemel.com",
            "X-Forwarded-For": "192.0.2.10"})
        assert response.json == {"scheme": "https", "host": "tracker.avemel.com", "client": "192.0.2.10"}

    monkeypatch.setitem(sys.modules, "waitress", SimpleNamespace(serve=serve))
    cli.cmd_serve(args())
    assert len(called) == 1


def test_waitress_runtime_importerror_never_triggers_fallback(hosting, monkeypatch):
    _, conn = hosting

    def serve(*a, **kw):
        raise ImportError("runtime server failure")

    monkeypatch.setitem(sys.modules, "waitress", SimpleNamespace(serve=serve))
    with pytest.raises(ImportError, match="runtime server failure"):
        cli.cmd_serve(args())
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        conn.execute("SELECT 1")


def test_cli_no_poll_dispatches_without_real_server(hosting, monkeypatch):
    called = []
    monkeypatch.setitem(sys.modules, "waitress", SimpleNamespace(serve=lambda *a, **kw: called.append(kw)))
    cli.main(["serve", "--no-poll", "--development"])
    assert len(called) == 1


def test_demo_can_use_local_development_server_without_waitress(tmp_path, monkeypatch):
    from mailtracker import demo, web
    from mailtracker.config import ROOT

    called = []
    monkeypatch.setitem(sys.modules, "waitress", None)
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "build_classifier", lambda *a: object())
    monkeypatch.setattr(demo, "seed", lambda *a: None)
    monkeypatch.setattr(web, "create_app", lambda *a, **kw: SimpleNamespace(run=lambda **opts: called.append(opts)))
    cli.cmd_demo(SimpleNamespace(config=str(tmp_path / "absent.yaml"), staff=str(ROOT / "staff.demo.example.yaml"),
                                 route_via_manager=False, no_serve=False))
    assert called == [{"host": "127.0.0.1", "port": 5000, "debug": False, "use_reloader": False}]
