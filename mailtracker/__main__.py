"""Command line entry point:  python -m mailtracker <command>"""
from __future__ import annotations

import argparse
import getpass
import ipaddress
import logging
import os
import sys
import threading
import time
from pathlib import Path

from werkzeug.security import generate_password_hash

from . import db
from .classifier import Directory, build_classifier
from .config import ConfigurationError, ROOT, load_config, load_staff, staff_path, validate_web_config
from .org import OrgImportError, build_staff, read_rows, write_staff_yaml
from .observability import SafeJSONFormatter, WorkerHealth, configured_logging, event, worker_health
from .pipeline import Pipeline
from .sources import GraphMailboxesSource, build_source

log = logging.getLogger("mailtracker")


def _setup(args):
    cfg = load_config(args.config)
    if getattr(args, "cmd", None) == "serve":
        production = not getattr(args, "development", False)
        validate_web_config(cfg, production=production,
                            bind_host=cfg.get("dashboard", {}).get("host", "127.0.0.1"))
        if not production and cfg.get("dashboard", {}).get("behind_proxy"):
            proxy = cfg["dashboard"].get("trusted_proxy")
            try:
                proxy_ip = ipaddress.ip_address(proxy)
                if proxy_ip.is_unspecified or proxy_ip.is_multicast:
                    raise ValueError
            except (TypeError, ValueError):
                raise ConfigurationError("dashboard.trusted_proxy must be a specific IP address") from None
    if getattr(args, "db", None):
        cfg["database"] = args.db
    staff = load_staff(args.staff)
    conn = db.connect(cfg["database"])
    db.sync_staff(conn, staff)
    directory = Directory(staff)
    return cfg, conn, directory


_last_presence = [0.0]


def sync_presence(cfg, conn, force: bool = False, *, health=None) -> None:
    """Every 30 minutes, record Outlook out-of-office replies as leave (graph_mailboxes mode)."""
    if cfg.get("mail_source") != "graph_mailboxes" or not cfg["graph"].get("sync_out_of_office", True):
        return
    if not force and time.time() - _last_presence[0] < 1800:
        return
    _last_presence[0] = time.time()
    from .presence import sync_out_of_office
    boxes = [r[0] for r in conn.execute("SELECT email FROM staff WHERE active=1")]
    try:
        res = sync_out_of_office(conn, cfg["graph"], boxes)
        event("presence_completed", count=len(res["away"]))
        if res["skipped"]:
            if health is not None:
                health.record_failure()
            event("presence_failed", logging.WARNING, count=len(res["skipped"]))
    except Exception:
        if health is not None:
            health.record_failure()
        event("presence_failed", logging.ERROR, error=True)


def poll_once(cfg, pipeline) -> int:
    health = getattr(pipeline, "worker_health", None)
    sync_presence(cfg, pipeline.conn, health=health)
    pipeline.source_retry_after_seconds = None
    try:
        source = build_source(cfg, pipeline.conn)
    except Exception:
        if health is not None:
            health.record_failure()
        event("source_read_failed", logging.ERROR, error=True)
        return _run_recovery_sweep(pipeline, health)
    if health is not None:
        source.on_error = health.record_failure
    source.stop_event = getattr(pipeline, "stop_event", None)

    def remember_retry_after(seconds):
        current = getattr(pipeline, "source_retry_after_seconds", None)
        if current is None or seconds > current:
            pipeline.source_retry_after_seconds = seconds

    source.on_retry_after = remember_retry_after
    if isinstance(source, GraphMailboxesSource):
        try:
            expire_raw = getattr(pipeline, "expire_graph_quarantine_raw", None)
            if expire_raw is not None:
                expire_raw()
            for page in source.fetch_delta_pages():
                pipeline.store_graph_delta_page(page)
        except Exception:
            if health is not None:
                health.record_failure()
            event("poll_failed", logging.ERROR, error=True)
        return _run_recovery_sweep(pipeline, health)
    created = 0
    try:
        for raw, ack in source.fetch():
            try:
                created += len(pipeline.ingest_raw(raw))
                ack()
            except Exception:
                if health is not None:
                    health.record_failure()
                event("message_failed", logging.ERROR, error=True)
    except Exception:
        if health is not None:
            health.record_failure()
        event("source_read_failed", logging.ERROR, error=True)
    return created + _run_recovery_sweep(pipeline, health)


def _run_recovery_sweep(pipeline, health=None) -> int:
    sweep = getattr(pipeline, "process_due_stored_emails", None)
    stop = getattr(pipeline, "stop_event", None)
    if sweep is None or (stop is not None and stop.is_set()):
        return 0
    try:
        return sweep()
    except Exception:
        if health is not None:
            health.record_failure()
        event("poll_failed", logging.ERROR, error=True)
        return 0


def poll_forever(cfg, pipeline, stop: threading.Event, health=None):
    try:
        interval = int(cfg.get("poll_seconds", 120))
    except (TypeError, ValueError, OverflowError):
        interval = 120
    interval = max(1, interval)
    health = health if health is not None else WorkerHealth(enabled=True)
    pipeline.worker_health = health
    connection = None
    pipeline.stop_event = stop
    event("worker_started")
    try:
        connection = db.connect(cfg["database"], initialize=False)
        pipeline.conn = connection
        while not stop.is_set():
            health.begin()
            started = time.monotonic()
            pipeline.source_retry_after_seconds = None
            event("poll_started")
            try:
                n = poll_once(cfg, pipeline)
                success = health.complete()
                event("poll_completed" if success else "poll_failed", logging.INFO if success else logging.WARNING,
                      created=n, duration_ms=int((time.monotonic() - started) * 1000))
            except Exception:
                health.complete(False)
                event("poll_failed", logging.ERROR, error=True, interval_seconds=interval)
            retry_after = getattr(pipeline, "source_retry_after_seconds", None)
            delay = max(interval, retry_after) if isinstance(retry_after, (int, float)) else interval
            stop.wait(delay)
    except BaseException:
        # Do not pass private exception text to threading's default stderr hook.
        event("worker_terminated", logging.ERROR, error=True)
    finally:
        try:
            if connection is not None:
                connection.close()
        except Exception:
            event("worker_terminated", logging.ERROR, error=True)
        finally:
            pipeline.conn = None
            pipeline.stop_event = None
            health.finish(expected=stop.is_set())
            event("worker_stopped")


def cmd_init(args):
    cfg, conn, directory = _setup(args)
    print(f"Database ready at {cfg['database']} with {len(directory.staff)} staff member(s).")
    clf = build_classifier(cfg, directory)
    print(f"Classifier: {'Claude AI (rules as fallback)' if clf.__class__.__name__ == 'FallbackClassifier' else 'rules only (set ANTHROPIC_API_KEY to enable AI)'}")


def cmd_backup(args):
    import sqlite3
    from .backup import backup_lock, create_backup, prune_backups

    cfg = load_config(args.config)
    destination = Path(args.destination or cfg["backup_directory"])
    if not destination.is_absolute():
        destination = ROOT / destination
    retention = cfg.get("backup_retention", 30)
    if type(retention) is not int or retention < 1:
        sys.exit("Backup failed: backup_retention must be a positive integer")
    try:
        with backup_lock(destination, cfg["database"]):
            target = create_backup(cfg["database"], destination)
            removed = prune_backups(destination, retention, target)
    except (OSError, ValueError, sqlite3.Error) as exc:
        sys.exit(f"Backup failed: {exc}")
    print(f"Verified backup: {target}")
    print(f"Retention: kept {retention} verified backup(s), removed {len(removed)} older backup(s).")


def cmd_set_password(args):
    cfg, conn, directory = _setup(args)
    email = args.email.lower()
    if email not in directory.by_email:
        sys.exit(f"{email} is not in staff.yaml")
    pw = args.password or getpass.getpass(f"New password for {email}: ")
    if len(pw) < 8:
        sys.exit("Use at least 8 characters.")
    with conn:
        conn.execute("INSERT INTO users(email, password_hash) VALUES (?,?) "
                     "ON CONFLICT(email) DO UPDATE SET password_hash=excluded.password_hash",
                     (email, generate_password_hash(pw)))
    print(f"Password set for {email}.")


def cmd_poll(args):
    cfg, conn, directory = _setup(args)
    pipeline = Pipeline(conn, cfg, directory, build_classifier(cfg, directory))
    print(f"Created {poll_once(cfg, pipeline)} task(s).")


def cmd_import(args):
    cfg, conn, directory = _setup(args)
    pipeline = Pipeline(conn, cfg, directory, build_classifier(cfg, directory))
    total = 0
    for pattern in args.files:
        paths = sorted(Path().glob(pattern)) if any(c in pattern for c in "*?[") else [Path(pattern)]
        for p in paths:
            ids = pipeline.ingest_raw(p.read_bytes())
            total += len(ids)
            print(f"{p}: {len(ids)} task(s)")
    print(f"Created {total} task(s).")


def cmd_import_org(args):
    target = staff_path(args.staff)
    try:
        existing = load_staff(target) if target.exists() else []
        staff, notes = build_staff(read_rows(args.file), existing)
    except (OrgImportError, ValueError) as exc:
        sys.exit(f"Import failed: {exc}")
    for n in notes:
        print(f"note: {n}")
    managers = [s for s in staff if s.role != "staff"]
    print(f"{len(staff)} staff, {len(managers)} manager/admin(s):")
    by_mgr: dict[str, list] = {}
    for s in staff:
        by_mgr.setdefault(s.manager, []).append(s)

    def show(email, depth):
        for s in by_mgr.get(email, []):
            print(f"  {'   ' * depth}- {s.name} <{s.email}> {s.title} [{s.role}]")
            show(s.email, depth + 1)
    show("", 0)
    if args.dry_run:
        print("Dry run: nothing written.")
        return
    backup = write_staff_yaml(staff, target)
    print(f"Wrote {target}" + (f" (previous file saved as {backup.name})" if backup else ""))
    cfg = load_config(args.config)
    conn = db.connect(cfg["database"])
    db.sync_staff(conn, staff)
    print("Database updated. Restart a running tracker, or import from the Organogram page to apply live.")


def cmd_check(args):
    """Go-live check: Microsoft 365 credentials, mailbox access, out-of-office access, sign-in settings."""
    import httpx
    from .sources import GRAPH, graph_app_token
    cfg, conn, directory = _setup(args)
    g = cfg["graph"]
    problems = 0
    print(f"Mail source: {cfg['mail_source']}")
    print(f"AI: {'Claude' if os.environ.get('ANTHROPIC_API_KEY') else 'rules only (ANTHROPIC_API_KEY not set)'}")
    print(f"Sign in with Microsoft: {'on' if cfg['auth'].get('microsoft') else 'off'}; "
          f"public_url: {cfg['dashboard'].get('public_url') or '(not set)'}")
    if cfg["auth"].get("microsoft") and not cfg["dashboard"].get("public_url", "").startswith("https://"):
        print("  ! public_url must be the https:// address staff use (Microsoft requires HTTPS)")
        problems += 1
    if cfg["mail_source"] not in ("graph", "graph_mailboxes", "graph_delta"):
        return
    try:
        with httpx.Client(timeout=30) as http:
            http.headers["Authorization"] = f"Bearer {graph_app_token(http, g)}"
            print("Microsoft 365 app sign-in: OK")
            boxes = [s.email for s in directory.staff]
            if cfg["mail_source"] == "graph":
                boxes = [g["mailbox"]]
            elif cfg["mail_source"] == "graph_delta":
                from .config import configured_graph_delta_mailboxes
                boxes = configured_graph_delta_mailboxes(cfg)
            print(f"\n{'Mailbox':42} {'Read mail':10} {'Out-of-office':14}")
            for m in boxes:
                r1 = http.get(f"{GRAPH}/users/{m}/mailFolders/inbox?$select=id")
                r2 = (http.get(f"{GRAPH}/users/{m}/mailboxSettings/automaticRepliesSetting")
                      if cfg["mail_source"] != "graph_delta" and g.get("sync_out_of_office", True)
                      else None)
                ok1 = "OK" if r1.status_code == 200 else f"NO ({r1.status_code})"
                ok2 = "not used" if r2 is None else ("OK" if r2.status_code == 200 else f"NO ({r2.status_code})")
                problems += r1.status_code != 200
                print(f"{m:42} {ok1:10} {ok2:14}")
    except Exception as exc:  # noqa: BLE001
        print(f"Microsoft 365 connection failed: {exc}")
        problems += 1
    print("\nAll good." if not problems else f"\n{problems} problem(s) - see README 'Microsoft 365 setup'.")
    print("403 = permission not granted or mailbox outside the access policy; 404 = no such mailbox.")


def cmd_serve(args):
    try:
        from waitress import serve
    except ImportError:
        event("application_failed", logging.ERROR)
        sys.exit("Production serve requires Waitress. Install dependencies with: "
                 "python -m pip install -r requirements.txt")
    from .web import create_app

    try:
        cfg, conn, directory = _setup(args)
    except ConfigurationError as exc:
        event("application_failed", logging.ERROR)
        sys.exit(f"Configuration error: {exc}")
    setup_closed = False
    try:
        with configured_logging(cfg, verbose=getattr(args, "verbose", False)) as log_handler:
            event("application_starting")
            stop = threading.Event()
            worker = None
            def reload(staff):
                directory = Directory(staff)
                pipeline.reload(directory, build_classifier(cfg, directory))
                event("staff_reloaded", count=len(staff))

            try:
                health = worker_health(cfg, enabled=not args.no_poll)
                health.log_handler = log_handler
                host = cfg["dashboard"].get("host", "127.0.0.1")
                if host == "localhost":
                    host = "127.0.0.1"
                try:
                    bind_ip = ipaddress.ip_address(host)
                except ValueError:
                    if getattr(args, "development", False):
                        sys.exit("Development requires loopback dashboard.host")
                    sys.exit("dashboard.host must be a specific IPv4 or IPv6 address")
                if getattr(args, "development", False) and not bind_ip.is_loopback:
                    sys.exit("Development requires loopback dashboard.host")
                if bind_ip.is_unspecified or bind_ip.is_multicast:
                    sys.exit("dashboard.host must be a specific IPv4 or IPv6 address")
                port = int(cfg["dashboard"]["port"])
                pipeline = Pipeline(None, cfg, directory, build_classifier(cfg, directory))
                try:
                    app = create_app(cfg, conn, staff_file=staff_path(args.staff), on_staff_change=reload,
                                     production=not getattr(args, "development", False), health=health)
                finally:
                    conn.close()
                    setup_closed = True
                server_options = {"clear_untrusted_proxy_headers": True}
                if cfg["dashboard"].get("behind_proxy"):
                    server_options.update(trusted_proxy=cfg["dashboard"]["trusted_proxy"], trusted_proxy_count=1,
                                          trusted_proxy_headers={"x-forwarded-for", "x-forwarded-proto", "x-forwarded-host"})
                if not args.no_poll:
                    worker = threading.Thread(target=poll_forever, args=(cfg, pipeline, stop, health), daemon=True)
                    health.attach(worker)
                    worker.start()
                event("application_started")
                serve(app, host=host, port=port, **server_options)
            except BaseException:
                event("application_failed", logging.ERROR, error=True)
                raise
            finally:
                event("application_stopping")
                stop.set()
                if worker is not None and worker.ident is not None:
                    worker.join()
                event("application_stopped")
    except ConfigurationError as exc:
        sys.exit(f"Configuration error: {exc}")
    finally:
        if not setup_closed:
            conn.close()


def cmd_demo(args):
    from .demo import require_test_addresses, seed
    from .demo_filesystem import DemoFilesystemSafety
    from .web import create_app

    cfg = load_config(args.config)
    configured_database = cfg["database"]
    safety = DemoFilesystemSafety(ROOT, configured_database)
    safety.validate_preflight()
    demo_db_path = safety.database
    demo_db = str(demo_db_path)
    cfg["database"] = demo_db
    cfg["environment"] = "demo"
    cfg["company_domain"] = "northstar.demo.test"
    cfg.setdefault("ai", {})["enabled"] = False
    cfg["auth"] = {"microsoft": False, "password_login": True}
    cfg["dashboard"].update(host="127.0.0.1", public_url="", behind_proxy=False)
    if args.route_via_manager:
        cfg["routing"]["mode"] = "manager"
    if args.staff:
        custom_staff_input = staff_path(args.staff)
        safety.validate_staff_input(custom_staff_input)
        staff = load_staff(custom_staff_input)
    else:  # build the staff list from the sample organogram, as a real install would
        staff, _ = build_staff(read_rows(ROOT / "organogram.demo.example.csv"))
        custom_staff_input = None
    demo_staff = safety.staff
    synthetic_addresses = [address for member in staff for address in (member.email, *member.aliases)]
    require_test_addresses(synthetic_addresses)

    # This second complete check happens before directory creation, deletion,
    # generated staff output, or SQLite initialization.
    safety.validate_preflight()
    if custom_staff_input is not None:
        safety.validate_staff_input(custom_staff_input)
    safety.ensure_data_directory()
    safety.validate_startup_destinations()

    if safety.validate_path("database", demo_db_path):
        safety.validate_startup_destinations()
        safety.validate_path("database", demo_db_path)
        os.remove(demo_db)

    validate_staff_destination = lambda path, *, allow_existing=True: safety.validate_write_path(
        "staff", path, allow_existing=allow_existing)
    safety.validate_startup_destinations()
    write_staff_yaml(staff, demo_staff, validate_destination=validate_staff_destination)
    safety.validate_startup_destinations()

    conn = db.connect(demo_db)
    try:
        db.sync_staff(conn, staff)
        directory = Directory(staff)
        pipeline = Pipeline(conn, cfg, directory, build_classifier(cfg, directory))
        seed(pipeline, conn, [s.email for s in staff])
        with conn:
            for s in staff:
                conn.execute("INSERT OR REPLACE INTO users(email, password_hash) VALUES (?,?)",
                             (s.email, generate_password_hash("demo1234")))
        print(f"Demo database built at {demo_db}. Sign in as any staff email with password demo1234 "
              f"(e.g. {staff[0].email}).")
        if args.no_serve:
            return

        def reload(new_staff):
            directory = Directory(new_staff)
            pipeline.reload(directory, build_classifier(cfg, directory))

        app = create_app(
            cfg, conn, staff_file=demo_staff, on_staff_change=reload,
            write_path_guard=safety.validate_write_path,
        )
        port = int(cfg["dashboard"]["port"])
        print(f"Dashboard: http://localhost:{port}")
        app.run(host=cfg["dashboard"]["host"], port=port, debug=False, use_reloader=False)
    finally:
        conn.close()


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m mailtracker", description=__doc__)
    p.add_argument("--config", help="path to config.yaml")
    p.add_argument("--staff", help="path to staff.yaml")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create the database and load staff.yaml").set_defaults(fn=cmd_init)
    sp = sub.add_parser("backup", help="create a verified online SQLite backup")
    sp.add_argument("--destination", help="backup directory (overrides backup_directory in config.yaml)")
    sp.set_defaults(fn=cmd_backup)
    sp = sub.add_parser("set-password", help="set a dashboard password for a staff member")
    sp.add_argument("email")
    sp.add_argument("--password", help="(otherwise prompted)")
    sp.set_defaults(fn=cmd_set_password)
    sub.add_parser("poll", help="read new mail once and exit").set_defaults(fn=cmd_poll)
    sub.add_parser("check", help="go-live check of Microsoft 365 access and settings").set_defaults(fn=cmd_check)
    sp = sub.add_parser("import-org", help="build staff.yaml from an organogram CSV/Excel file")
    sp.add_argument("file")
    sp.add_argument("--dry-run", action="store_true", help="show the result without writing anything")
    sp.set_defaults(fn=cmd_import_org)
    sp = sub.add_parser("import", help="process saved .eml files (testing / backfill)")
    sp.add_argument("files", nargs="+")
    sp.set_defaults(fn=cmd_import)
    sp = sub.add_parser("serve", help="run the dashboard and poll the mailbox continuously")
    sp.add_argument("--development", action="store_true", help="explicit local configuration; still loopback Waitress")
    sp.add_argument("--no-poll", action="store_true", help="dashboard only")
    sp.set_defaults(fn=cmd_serve)
    sp = sub.add_parser("demo", help="build a demo database from sample emails and open the dashboard")
    sp.add_argument("--no-serve", action="store_true")
    sp.add_argument("--route-via-manager", action="store_true",
                    help="send new tasks to the manager for delegation (routing.mode: manager)")
    sp.set_defaults(fn=cmd_demo)

    args = p.parse_args(argv)
    console = logging.StreamHandler()
    console.setFormatter(SafeJSONFormatter())
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, handlers=[console])
    try:
        args.fn(args)
    except Exception:
        if args.cmd != "serve":
            raise
        event("application_failed", logging.ERROR, error=True)
        sys.exit("Application failed; inspect application.jsonl and service logs.")


if __name__ == "__main__":
    main()
