"""Flask web app: personal trackers, delegation, organogram and the manager oversight dashboard."""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import secrets
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID

import httpx
import jwt

from flask import (Flask, Response, abort, flash, g, redirect, render_template, request,
                   session, url_for)
from flask.sessions import SecureCookieSessionInterface
from flask_wtf.csrf import CSRFError, CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash
from werkzeug.local import LocalProxy

from . import db, org
from .capacity import availability, away_on, leave_periods, rank_candidates, recommend
from .config import Staff, load_staff, validate_web_config
from .classifier import Directory, TaskDraft, eligible_for_automatic_assignment
from .observability import WorkerHealth, monitoring_digest
from .pipeline import Pipeline, add_member, delegate, refresh_risk, remove_member
from .email_recovery import reconstruct_email
from .scheduling import Calendar

STATUSES = ["open", "in_progress", "blocked", "done"]
PRIORITIES = ["urgent", "high", "normal", "low"]


def create_app(cfg: dict, conn, staff_file: str | Path | None = None, on_staff_change=None,
               *, production: bool | None = None, health=None, write_path_guard=None) -> Flask:
    """on_staff_change(staff_list) is called after an organogram import so the mail
    pipeline picks up the new directory without a restart."""
    settings = validate_web_config(cfg, production=production)
    app = Flask(__name__)
    app.config["SECRET_KEY"] = settings["secret_key"]
    # Per-app salt separates both signing and verification, even with a shared key.
    app.session_interface = SecureCookieSessionInterface()
    app.session_interface.salt = f"avemel-session-v1:{settings['session_environment']}"
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(minutes=settings["session_lifetime_minutes"])
    app.config["SESSION_REFRESH_EACH_REQUEST"] = True
    CSRFProtect(app)

    @app.errorhandler(CSRFError)
    def csrf_error(error):
        return render_template("csrf_error.html"), 400

    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024
    app.extensions["worker_health"] = health if health is not None else WorkerHealth()
    health_credential = monitoring_digest(cfg)

    @app.get("/health")
    def health_status():
        scheme, _, credential = request.headers.get("Authorization", "").partition(" ")
        authorized = (health_credential is not None and scheme.lower() == "bearer"
                      and 0 < len(credential) <= 256 and credential.isascii() and not request.query_string
                      and secrets.compare_digest(hashlib.sha256(credential.encode("utf-8")).digest(), health_credential))
        if not authorized:
            response = app.json.response({"error": "Unauthorized"})
            response.status_code = 401
            response.headers["WWW-Authenticate"] = 'Bearer realm="health"'
            response.headers["Cache-Control"] = "no-store"
            return response
        payload, status = app.extensions["worker_health"].snapshot()
        response = app.json.response(payload)
        response.status_code = status
        response.headers["Cache-Control"] = "no-store"
        return response

    sch = cfg["scheduling"]
    cal = Calendar(sch["workdays"], sch.get("holidays", []), sch["workday_hours"])
    pending_org = Path(cfg["database"]).with_name("org_import_pending.json")
    auth_cfg = cfg.get("auth", {})
    graph_cfg = cfg.get("graph", {})
    if auth_cfg.get("microsoft"):
        tenant = str(graph_cfg.get("tenant_id", ""))
        try:
            if str(UUID(tenant)) != tenant.lower():
                raise ValueError
        except ValueError:
            raise ValueError("Microsoft sign-in requires a specific tenant GUID") from None
    ms_login = bool(auth_cfg.get("microsoft") and graph_cfg.get("tenant_id") and graph_cfg.get("client_id"))
    password_login = auth_cfg.get("password_login", False)
    if cfg["dashboard"].get("behind_proxy"):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.config["SESSION_COOKIE_SECURE"] = settings["secure_cookie"]
    app.config.setdefault("HTTP_TRANSPORT", None)   # tests inject a mock transport here
    app.jinja_env.globals.update(STATUSES=STATUSES, PRIORITIES=PRIORITIES, ms_login=ms_login,
                                 password_login=password_login,
                                 routing_mode=cfg.get("routing", {}).get("mode", "direct"))

    # ------------------------------------------------------------ helpers

    # The supplied connection is used only to locate the initialized database.
    database = conn.execute("PRAGMA database_list").fetchone()[2]
    if not database:
        raise ValueError("The web app requires a file-backed SQLite database")

    def request_connection():
        if "db_conn" not in g:
            if write_path_guard is not None:
                write_path_guard("database", database)
            g.db_conn = db.connect(database, initialize=False)
        return g.db_conn

    @app.teardown_appcontext
    def close_connection(error):
        connection = g.pop("db_conn", None)
        if connection is not None:
            connection.close()  # Rolls back any unfinished transaction; never commits.

    conn = LocalProxy(request_connection)

    def staff_row(email):
        return conn.execute("SELECT * FROM staff WHERE email=?", (email,)).fetchone()

    def active_staff():
        return conn.execute("SELECT * FROM staff WHERE active=1 ORDER BY name").fetchall()

    def visible_emails(user) -> list[str]:
        """Admin: everyone. Manager: self + whole reporting line below. Staff: self."""
        if user["role"] == "admin":
            return [r["email"] for r in active_staff()]
        if user["role"] == "manager":
            return [user["email"], *org.subordinates(active_staff(), user["email"])]
        return [user["email"]]

    def can_manage(owner_email) -> bool:
        """May edit, reassign, delegate and add members to tasks owned by owner_email."""
        u = g.user
        return u["role"] == "admin" or (u["role"] == "manager" and owner_email in g.visible)

    def assignable() -> list:
        """People the current user may assign or add to tasks."""
        if g.user["role"] == "admin":
            return active_staff()
        if g.user["role"] == "manager":
            return [r for r in active_staff() if r["email"] in g.visible]
        return []

    def is_member(task_id, email) -> bool:
        return conn.execute("SELECT 1 FROM task_members WHERE task_id=? AND staff_email=?",
                            (task_id, email)).fetchone() is not None

    def login_required(view):
        @wraps(view)
        def wrapped(*a, **kw):
            email = session.get("user")
            user = staff_row(email) if email else None
            if not user or not user["active"]:
                return redirect(url_for("login", next=request.path))
            g.user = user
            g.visible = visible_emails(user)
            return view(*a, **kw)
        return wrapped

    def manager_required(view):
        @wraps(view)
        def wrapped(*a, **kw):
            if g.user["role"] not in ("admin", "manager"):
                abort(403)
            return view(*a, **kw)
        return login_required(wrapped)

    def metrics_for(email: str, today: date) -> dict:
        t = today.isoformat()
        month_ago = (today - timedelta(days=30)).isoformat()
        week_end = (today + timedelta(days=6 - today.weekday())).isoformat()
        q = lambda sql, *p: conn.execute(sql, (email, *p)).fetchone()[0]  # noqa: E731
        open_n = q("SELECT COUNT(*) FROM tasks WHERE staff_email=? AND status='open'")
        prog = q("SELECT COUNT(*) FROM tasks WHERE staff_email=? AND status='in_progress'")
        blocked = q("SELECT COUNT(*) FROM tasks WHERE staff_email=? AND status='blocked'")
        overdue = q("SELECT COUNT(*) FROM tasks WHERE staff_email=? AND status!='done' AND due_date<?", t)
        due_week = q("SELECT COUNT(*) FROM tasks WHERE staff_email=? AND status!='done' AND due_date BETWEEN ? AND ?",
                     t, week_end)
        at_risk = q("SELECT COUNT(*) FROM tasks WHERE staff_email=? AND status!='done' AND at_risk=1")
        to_delegate = q("SELECT COUNT(*) FROM tasks WHERE staff_email=? AND status!='done' AND needs_delegation=1")
        team_tasks = q("SELECT COUNT(*) FROM task_members m JOIN tasks t ON t.id=m.task_id "
                       "WHERE m.staff_email=? AND t.status!='done'")
        done30 = q("SELECT COUNT(*) FROM tasks WHERE staff_email=? AND status='done' AND completed_at>=?", month_ago)
        ontime30 = q("SELECT COUNT(*) FROM tasks WHERE staff_email=? AND status='done' AND completed_at>=? "
                     "AND date(completed_at)<=due_date", month_ago)
        cycle = q("SELECT AVG(julianday(completed_at)-julianday(created_at)) FROM tasks "
                  "WHERE staff_email=? AND status='done' AND completed_at>=?", month_ago)
        hours = q("SELECT COALESCE(SUM(estimated_hours),0) FROM tasks WHERE staff_email=? AND status!='done' "
                  "AND needs_delegation=0")
        capacity = cal.workdays_between(cal.next_workday(today), cal.add_workdays(today, 9)) * cal.workday_hours
        util = round(100 * hours / capacity) if capacity else 0
        free10 = availability(conn, email, 0, cal.add_workdays(today, 9), cal, today).free
        away = away_on(conn, email, today)
        on_time = round(100 * ontime30 / done30) if done30 else None
        health = "red" if overdue or util > 110 else \
            "amber" if at_risk or blocked or to_delegate or util > 85 else "green"
        return dict(open=open_n, in_progress=prog, blocked=blocked, overdue=overdue, due_week=due_week,
                    at_risk=at_risk, to_delegate=to_delegate, team_tasks=team_tasks, done30=done30,
                    on_time=on_time, cycle_days=round(cycle, 1) if cycle is not None else None,
                    hours=round(hours, 1), utilisation=util, health=health, free10=free10,
                    away_until=away[1] if away else None)

    def tasks_query(where: str, params: tuple, order="due_date, id"):
        return conn.execute(
            f"SELECT t.*, s.name AS staff_name, sg.name AS suggested_name, "
            f"(SELECT GROUP_CONCAT(ms.name, ', ') FROM task_members m JOIN staff ms ON ms.email=m.staff_email "
            f" WHERE m.task_id=t.id) AS member_names "
            f"FROM tasks t JOIN staff s ON s.email=t.staff_email LEFT JOIN staff sg ON sg.email=t.suggested_email "
            f"WHERE {where} ORDER BY {order}", params).fetchall()

    def in_clause(emails):
        return ",".join("?" * len(emails)) or "''"

    def load_task(task_id):
        t = tasks_query("t.id=?", (task_id,))
        if not t:
            abort(404)
        t = t[0]
        if t["staff_email"] not in g.visible and not is_member(task_id, g.user["email"]):
            abort(403)
        return t

    def back(default):
        ref = request.form.get("next") or ""
        return redirect(ref if ref.startswith("/") and not ref.startswith("//") else default)

    def candidates(t):
        """Everyone the user may allocate this task to, ranked by free time and job fit."""
        due = date.fromisoformat(t["due_date"])
        text = f"{t['title']}\n{t['description'] or ''}"
        return rank_candidates(conn, assignable(), float(t["estimated_hours"]), due, cal, text,
                               exclude=t["id"], prefer=t["suggested_email"])

    def allocation_guard(t, target: str, action: str, extra: dict | None = None):
        """Stop an allocation that would overload someone. Returns a confirmation page, or None
        when it fits (or the user chose to go ahead / move the due date)."""
        f = request.form
        if f.get("override") == "1":
            return None
        a = availability(conn, target, float(t["estimated_hours"]), date.fromisoformat(t["due_date"]), cal,
                         exclude=t["id"])
        if a.fits:
            return None
        cands = [c for c in candidates(t) if c["avail"].fits and c["email"] != target]
        fields = {k: f.getlist(k) for k in f.keys() if k not in ("override", "new_due")}
        # The initial post contains one target. On confirmation the template's
        # selected target supersedes that preserved value without duplication.
        if len(fields.get("staff_email", [])) > 1:
            fields["staff_email"] = fields["staff_email"][-1:]
        fields.update(extra or {})
        return render_template("confirm_allocation.html", t=t, target=staff_row(target), a=a, cands=cands[:5],
                               action=action, fields=fields)

    def apply_new_due(task_id, actor):
        """Move the due date when the user picked 'assign and move due date'."""
        nd = request.form.get("new_due")
        if nd:
            date.fromisoformat(nd)
            conn.execute("UPDATE tasks SET due_date=?, due_source='manual', due_reason=?, updated_at=? WHERE id=?",
                         (nd, "moved so the assignee has time", db.now(), task_id))
            db.log_event(conn, task_id, "updated", f"due moved to {nd} to fit the assignee's workload", actor)

    # ------------------------------------------------------------ auth

    def staff_for_addresses(addresses) -> dict | None:
        wanted = {a.strip().lower() for a in addresses if a and "@" in a}
        for r in active_staff():
            mine = {r["email"], *[(a or "").strip().lower() for a in (r["aliases"] or "").split(",")]}
            if wanted & mine:
                return r
        return None

    def redirect_uri() -> str:
        base = (cfg["dashboard"].get("public_url") or "").rstrip("/")
        return f"{base}/auth/callback" if base else url_for("auth_callback", _external=True)

    def b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    def safe_next(nxt: str) -> str:
        return nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("home")

    @app.route("/login/microsoft")
    def login_microsoft():
        if not ms_login:
            abort(404)
        verifier = secrets.token_urlsafe(64)
        o = {"state": secrets.token_urlsafe(24), "nonce": secrets.token_urlsafe(24), "verifier": verifier,
             "next": request.args.get("next", "")}
        session["oauth"] = o
        params = {
            "client_id": graph_cfg["client_id"], "response_type": "code", "redirect_uri": redirect_uri(),
            "response_mode": "query", "scope": "openid profile email User.Read", "state": o["state"],
            "nonce": o["nonce"], "code_challenge": b64url(hashlib.sha256(verifier.encode()).digest()),
            "code_challenge_method": "S256", "prompt": "select_account",
        }
        return redirect(f"https://login.microsoftonline.com/{graph_cfg['tenant_id']}/oauth2/v2.0/authorize?"
                        + urlencode(params))

    @app.route("/auth/callback")
    def auth_callback():
        if not ms_login:
            abort(404)
        o = session.pop("oauth", None)
        if request.args.get("error"):
            flash(f"Microsoft sign-in was cancelled or failed: {request.args.get('error_description', '')[:200]}")
            return redirect(url_for("login"))
        if not o or not secrets.compare_digest(request.args.get("state", ""), o["state"]):
            flash("Sign-in expired. Please try again.")
            return redirect(url_for("login"))
        try:
            with httpx.Client(timeout=30, transport=app.config["HTTP_TRANSPORT"]) as http:
                r = http.post(
                    f"https://login.microsoftonline.com/{graph_cfg['tenant_id']}/oauth2/v2.0/token",
                    data={"client_id": graph_cfg["client_id"],
                          "client_secret": os.environ.get(graph_cfg.get("client_secret_env", "GRAPH_CLIENT_SECRET"), ""),
                          "grant_type": "authorization_code", "code": request.args.get("code", ""),
                          "redirect_uri": redirect_uri(), "code_verifier": o["verifier"],
                          "scope": "openid profile email User.Read"})
                r.raise_for_status()
                tokens = r.json()
                tenant = graph_cfg["tenant_id"].lower()
                authority = f"https://login.microsoftonline.com/{tenant}"
                issuer = f"{authority}/v2.0"
                discovery = http.get(f"{authority}/v2.0/.well-known/openid-configuration")
                discovery.raise_for_status()
                metadata = discovery.json()
                # Never follow a token-supplied key URL or an untrusted discovery endpoint.
                trusted_keys = {f"{authority}/discovery/v2.0/keys",
                                "https://login.microsoftonline.com/common/discovery/v2.0/keys"}
                if metadata.get("issuer") != issuer or metadata.get("jwks_uri") not in trusted_keys:
                    raise ValueError("Invalid Microsoft discovery metadata")
                header = jwt.get_unverified_header(tokens["id_token"])
                if header.get("alg") != "RS256" or not header.get("kid"):
                    raise ValueError("Invalid ID token signing algorithm or key ID")
                response = http.get(metadata["jwks_uri"])
                response.raise_for_status()
                keys = [key for key in response.json()["keys"]
                        if key.get("kid") == header["kid"] and key.get("kty") == "RSA"
                        and key.get("use", "sig") == "sig" and key.get("alg", "RS256") == "RS256"]
                if len(keys) != 1:
                    raise ValueError("No unique Microsoft signing key")
                key = jwt.PyJWK.from_dict(keys[0], algorithm="RS256").key
                claims = jwt.decode(
                    tokens["id_token"], key, algorithms=["RS256"],
                    audience=graph_cfg["client_id"], issuer=issuer,
                    options={"require": ["iss", "aud", "exp", "nbf", "nonce", "tid"]})
                if not secrets.compare_digest(claims["nonce"], o["nonce"]):
                    raise ValueError("ID token does not match this app")
                if claims["tid"] != tenant:
                    raise ValueError("account is from another organisation")
                me = http.get("https://graph.microsoft.com/v1.0/me?$select=mail,userPrincipalName,proxyAddresses",
                              headers={"Authorization": f"Bearer {tokens['access_token']}"})
                me.raise_for_status()
                me = me.json()
        except (httpx.HTTPError, KeyError, ValueError, TypeError, jwt.PyJWTError):
            app.logger.warning("Microsoft sign-in failed")
            flash("Microsoft sign-in failed. Please try again.")
            return redirect(url_for("login"))
        addresses = [me.get("mail"), me.get("userPrincipalName"), claims.get("preferred_username"),
                     claims.get("email"),
                     *[p.split(":", 1)[1] for p in me.get("proxyAddresses") or [] if p.lower().startswith("smtp:")]]
        user = staff_for_addresses(addresses)
        if not user:
            flash(f"{me.get('mail') or me.get('userPrincipalName')} isn't on the organogram yet. "
                  "Ask the administrator to add you.")
            return redirect(url_for("login"))
        session.clear()
        session["user"] = user["email"]
        session.permanent = True
        return redirect(safe_next(o.get("next", "")))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        no_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        if request.method == "POST" and not password_login:
            abort(403)
        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            row = conn.execute("SELECT password_hash FROM users WHERE email=?", (email,)).fetchone()
            staff = staff_row(email)
            if row and staff and staff["active"] and check_password_hash(row["password_hash"],
                                                                         request.form.get("password", "")):
                session.clear()
                session["user"] = email
                session.permanent = True
                return redirect(safe_next(request.args.get("next", "")))
            flash("Wrong email or password.")
        return render_template("login.html", no_users=no_users)

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/")
    @login_required
    def home():
        if g.user["role"] in ("admin", "manager"):
            return redirect(url_for("dashboard"))
        return redirect(url_for("tracker", email=g.user["email"]))

    # ------------------------------------------------------------ oversight dashboard

    @app.route("/dashboard")
    @manager_required
    def dashboard():
        refresh_risk(conn, cal)
        today = date.today()
        # Optional team filter: a manager in view plus everyone under them.
        team = request.args.get("team", "").lower()
        scope = g.visible
        if team and team in g.visible:
            scope = [team, *org.subordinates(active_staff(), team)]
        people = conn.execute(
            f"SELECT * FROM staff WHERE email IN ({in_clause(scope)}) ORDER BY department, name", scope).fetchall()
        rows = [dict(staff=p, m=metrics_for(p["email"], today)) for p in people]
        tot = {k: sum((r["m"][k] or 0) for r in rows) for k in
               ("open", "in_progress", "blocked", "overdue", "due_week", "at_risk", "to_delegate", "done30")}
        on_time_vals = [r["m"]["on_time"] for r in rows if r["m"]["on_time"] is not None]
        tot["on_time"] = round(sum(on_time_vals) / len(on_time_vals)) if on_time_vals else None
        teams = [p for p in conn.execute(
            f"SELECT * FROM staff WHERE active=1 AND role IN ('manager','admin') AND email IN ({in_clause(g.visible)}) "
            "ORDER BY name", g.visible)]

        weeks = []
        monday = today - timedelta(days=today.weekday())
        for i in range(7, -1, -1):
            start = monday - timedelta(weeks=i)
            end = start + timedelta(days=7)
            rng = (start.isoformat(), end.isoformat(), *scope)
            n = conn.execute(f"SELECT COUNT(*) FROM tasks WHERE status='done' AND completed_at>=? AND completed_at<? "
                             f"AND staff_email IN ({in_clause(scope)})", rng).fetchone()[0]
            created = conn.execute(f"SELECT COUNT(*) FROM tasks WHERE created_at>=? AND created_at<? "
                                   f"AND staff_email IN ({in_clause(scope)})", rng).fetchone()[0]
            weeks.append(dict(label=start.strftime("%d %b"), done=n, created=created))
        peak = max([max(w["done"], w["created"]) for w in weeks] + [1])

        attention = tasks_query(
            f"t.status!='done' AND (t.due_date<? OR t.at_risk=1 OR t.status='blocked' OR t.priority='urgent' "
            f"OR t.needs_delegation=1) AND t.staff_email IN ({in_clause(scope)})", (today.isoformat(), *scope))
        recent_mail = conn.execute(
            "SELECT * FROM emails ORDER BY id DESC LIMIT 15").fetchall() if g.user["role"] == "admin" else []
        # Main tasks waiting for a manager to allocate: the user's own first, then their managers'.
        waiting = tasks_query(
            f"t.status!='done' AND t.needs_delegation=1 AND t.staff_email IN ({in_clause(scope)})",
            (*scope, g.user["email"]), "CASE WHEN t.staff_email=? THEN 0 ELSE 1 END, t.due_date, t.id")
        to_allocate = [dict(t=t, cands=candidates(t)) for t in waiting[:20]]
        cover = cover_needed(scope, today)
        return render_template("dashboard.html", rows=rows, tot=tot, weeks=weeks, peak=peak, teams=teams,
                               team=team, attention=attention, today=today.isoformat(), recent_mail=recent_mail,
                               to_allocate=to_allocate, n_waiting=len(waiting), cover=cover)

    # ------------------------------------------------------------ leave

    def can_edit_leave(email) -> bool:
        return email == g.user["email"] or can_manage(email)

    @app.route("/staff/<email>/leave", methods=["POST"])
    @login_required
    def add_leave(email):
        email = email.lower()
        if email not in g.visible or not can_edit_leave(email):
            abort(403)
        start = date.fromisoformat(request.form["start_date"])
        end = date.fromisoformat(request.form.get("end_date") or request.form["start_date"])
        if end < start:
            start, end = end, start
        with conn:
            conn.execute("INSERT INTO leave(staff_email, start_date, end_date, reason, source, created_by, created_at) "
                         "VALUES (?,?,?,?, 'manual', ?, ?)", (email, start.isoformat(), end.isoformat(),
                                                              request.form.get("reason", "")[:200], g.user["email"],
                                                              db.now()))
        flash_ok(f"Leave saved: {start:%d %b} to {end:%d %b}. New work for this period goes to the manager.")
        return redirect(url_for("tracker", email=email) + "#leave")

    @app.route("/leave/<int:leave_id>/delete", methods=["POST"])
    @login_required
    def delete_leave(leave_id):
        row = conn.execute("SELECT * FROM leave WHERE id=?", (leave_id,)).fetchone() or abort(404)
        if row["staff_email"] not in g.visible or not can_edit_leave(row["staff_email"]) or row["source"] != "manual":
            abort(403)
        with conn:
            conn.execute("DELETE FROM leave WHERE id=?", (leave_id,))
        return redirect(url_for("tracker", email=row["staff_email"]) + "#leave")

    def cover_needed(scope, today):
        """Open tasks whose lead is away today or on leave over the due date."""
        out = []
        for t in tasks_query(f"t.status!='done' AND t.needs_delegation=0 AND t.staff_email IN ({in_clause(scope)})",
                             tuple(scope)):
            due = date.fromisoformat(t["due_date"])
            for ls, le, reason, src in leave_periods(conn, t["staff_email"], today):
                if ls <= max(due, today) and le >= today:
                    out.append(dict(t=t, cands=candidates(t), away=(ls, le, reason)))
                    break
        return out

    # ------------------------------------------------------------ team board

    @app.route("/team")
    @manager_required
    def team_board():
        """Everything each person in the user's reporting line is working on, person by person."""
        refresh_risk(conn, cal)
        today = date.today()
        team = request.args.get("team", "").lower()
        scope = g.visible
        if team and team in g.visible:
            scope = [team, *org.subordinates(active_staff(), team)]
        person = request.args.get("person", "").lower()
        if person and person in scope:
            scope = [person]
        show_done = request.args.get("done") == "1"
        recent = (today - timedelta(days=7)).isoformat()
        done_clause = "" if show_done else " AND (t.status!='done' OR t.completed_at>=?)"
        people = conn.execute(f"SELECT * FROM staff WHERE active=1 AND email IN ({in_clause(scope)}) "
                              "ORDER BY department, name", scope).fetchall()
        boards = []
        for p in people:
            params = (p["email"], p["email"]) + (() if show_done else (recent,))
            rows = tasks_query(
                "(t.staff_email=? OR t.id IN (SELECT task_id FROM task_members WHERE staff_email=?))" + done_clause,
                params, "CASE t.status WHEN 'done' THEN 2 WHEN 'blocked' THEN 0 ELSE 1 END, t.due_date, t.id")
            m = metrics_for(p["email"], today)
            boards.append(dict(person=p, tasks=rows, m=m))
        teams = conn.execute(
            f"SELECT * FROM staff WHERE active=1 AND role IN ('manager','admin') AND email IN ({in_clause(g.visible)}) "
            "ORDER BY name", g.visible).fetchall()
        everyone = conn.execute(f"SELECT email, name FROM staff WHERE active=1 AND email IN ({in_clause(g.visible)}) "
                                "ORDER BY name", g.visible).fetchall()
        return render_template("team.html", boards=boards, teams=teams, team=team, person=person,
                               everyone=everyone, show_done=show_done, today=today.isoformat())

    # ------------------------------------------------------------ personal tracker

    @app.route("/staff/<email>")
    @login_required
    def tracker(email):
        email = email.lower()
        if email not in g.visible:
            abort(403)
        person = staff_row(email) or abort(404)
        refresh_risk(conn, cal)
        today = date.today()
        show_done = request.args.get("done") == "1"
        recent = (today - timedelta(days=14)).isoformat()
        where = "t.staff_email=? AND t.needs_delegation=0" + ("" if show_done else
                                                              " AND (t.status!='done' OR t.completed_at>=?)")
        params = (email,) if show_done else (email, recent)
        tasks = tasks_query(where, params, "CASE t.status WHEN 'done' THEN 1 ELSE 0 END, t.due_date, t.id")
        to_delegate = tasks_query("t.staff_email=? AND t.needs_delegation=1 AND t.status!='done'", (email,))
        team_tasks = tasks_query(
            "t.id IN (SELECT task_id FROM task_members WHERE staff_email=?) AND (t.status!='done' OR t.completed_at>=?)",
            (email, recent), "CASE t.status WHEN 'done' THEN 1 ELSE 0 END, t.due_date, t.id")
        reports = conn.execute("SELECT * FROM staff WHERE active=1 AND manager=? ORDER BY name", (email,)).fetchall()

        span = 21
        timeline = []
        for t in [*tasks, *team_tasks]:
            if t["status"] == "done":
                continue
            s = max(date.fromisoformat(t["planned_start"] or t["due_date"]), today)
            e = date.fromisoformat(t["due_date"])
            s_off = min((s - today).days, span - 1)
            e_off = min(max((e - today).days, s_off), span - 1)
            timeline.append(dict(task=t, left=100 * s_off / span, width=100 * (e_off - s_off + 1) / span,
                                 overdue=e < today, member=t["staff_email"] != email))
        days = [(today + timedelta(days=i)) for i in range(span)]
        to_delegate = [dict(t=t, cands=candidates(t)) for t in to_delegate] if can_manage(email) else \
            [dict(t=t, cands=[]) for t in to_delegate]
        leave_rows = conn.execute("SELECT * FROM leave WHERE staff_email=? AND (end_date IS NULL OR end_date>=?) "
                                  "ORDER BY start_date", (email, today.isoformat())).fetchall()
        return render_template("tracker.html", person=person, tasks=tasks, to_delegate=to_delegate,
                               leave_rows=leave_rows, edit_leave=can_edit_leave(email),
                               team_tasks=team_tasks, reports=reports, m=metrics_for(email, today),
                               timeline=timeline, days=days, today=today.isoformat(),
                               manage=can_manage(email), show_done=show_done, people=assignable(),
                               manager=staff_row(person["manager"]) if person["manager"] else None)

    # ------------------------------------------------------------ create / edit / assign

    @app.route("/tasks/new", methods=["GET", "POST"])
    @manager_required
    def new_task():
        people = assignable()
        allowed = {p["email"] for p in people}
        if request.method == "POST":
            f = request.form
            owner = f.get("staff_email", "").lower()
            if owner not in allowed or not f.get("title", "").strip():
                abort(400)
            due = f.get("new_due") or f.get("due_date") or cal.add_workdays(date.today(), 5).isoformat()
            date.fromisoformat(due)
            hours = float(f.get("estimated_hours") or 2)
            if not f.get("new_due"):
                draft = {"id": None, "title": f["title"], "description": f.get("description", ""),
                         "estimated_hours": hours, "due_date": due, "suggested_email": owner}
                page = allocation_guard(draft, owner, url_for("new_task"), {"due_date": [due]})
                if page:
                    return page
            with conn:
                cur = conn.execute(
                    """INSERT INTO tasks(staff_email, title, description, requester, priority, status, estimated_hours,
                       created_at, planned_start, due_date, due_source, due_reason, updated_at)
                       VALUES (?,?,?,?,?,'open',?,?,?,?,'manual',?,?)""",
                    (owner, f["title"].strip()[:140], f.get("description", ""),
                     f"{g.user['name']} <{g.user['email']}>", f.get("priority", "normal"), hours, db.now(),
                     date.today().isoformat(), due, f"set by {g.user['name']}", db.now()))
                db.log_event(conn, cur.lastrowid, "created", f"added manually for {owner}", g.user["email"])
                for m in f.getlist("members"):
                    if m.lower() in allowed:
                        add_member(conn, cur.lastrowid, m.lower(), g.user["email"])
            flash_ok("Task created.")
            return back(url_for("task", task_id=cur.lastrowid))
        return render_template("new_task.html", people=people,
                               preset=request.args.get("for", ""), today=date.today().isoformat())

    def flash_ok(msg):
        flash(msg, "ok")

    @app.route("/task/<int:task_id>", methods=["GET", "POST"])
    @login_required
    def task(task_id):
        t = load_task(task_id)
        manage = can_manage(t["staff_email"])
        if request.method == "POST":
            f = request.form
            if (manage and f.get("staff_email") and f["staff_email"] != t["staff_email"]
                    and not f.get("new_due")):
                check = dict(t)
                if f.get("estimated_hours"):
                    check["estimated_hours"] = float(f["estimated_hours"])
                if f.get("due_date"):
                    check["due_date"] = f["due_date"]
                page = allocation_guard(check, f["staff_email"], url_for("task", task_id=task_id))
                if page:
                    return page
            changes, fields = [], {}
            if f.get("status") in STATUSES and f["status"] != t["status"]:
                fields["status"] = f["status"]
                fields["completed_at"] = db.now() if f["status"] == "done" else None
                changes.append(f"status {t['status']} -> {f['status']}")
            if manage:
                if f.get("title", "").strip() and f["title"].strip() != t["title"]:
                    fields["title"] = f["title"].strip()[:140]
                    changes.append("title edited")
                if "description" in f and f["description"] != (t["description"] or ""):
                    fields["description"] = f["description"]
                    changes.append("description edited")
                if f.get("due_date") and f["due_date"] != t["due_date"] and not f.get("new_due"):
                    date.fromisoformat(f["due_date"])
                    fields.update(due_date=f["due_date"], due_source="manual",
                                  due_reason=f"changed by {g.user['name']}")
                    changes.append(f"due {t['due_date']} -> {f['due_date']}")
                if f.get("priority") in PRIORITIES and f["priority"] != t["priority"]:
                    fields["priority"] = f["priority"]
                    changes.append(f"priority {t['priority']} -> {f['priority']}")
                if f.get("estimated_hours"):
                    hrs = float(f["estimated_hours"])
                    if hrs != t["estimated_hours"]:
                        fields["estimated_hours"] = hrs
                        changes.append(f"estimate {t['estimated_hours']}h -> {hrs}h")
            with conn:
                if fields:
                    fields["updated_at"] = db.now()
                    sets = ", ".join(f"{k}=?" for k in fields)
                    conn.execute(f"UPDATE tasks SET {sets} WHERE id=?", (*fields.values(), task_id))
                    db.log_event(conn, task_id, "updated", "; ".join(changes), g.user["email"])
                if manage and f.get("staff_email") and f["staff_email"] != t["staff_email"]:
                    if f["staff_email"] not in {p["email"] for p in assignable()}:
                        abort(403)
                    apply_new_due(task_id, g.user["email"])
                    delegate(conn, task_id, f["staff_email"], g.user["email"], keep_as_member=False)
                if f.get("note", "").strip():
                    db.log_event(conn, task_id, "note", f["note"].strip()[:2000], g.user["email"])
            return back(url_for("task", task_id=task_id))
        mail = conn.execute("SELECT * FROM emails WHERE id=?", (t["email_id"],)).fetchone() if t["email_id"] else None
        events = conn.execute("SELECT * FROM task_events WHERE task_id=? ORDER BY id DESC", (task_id,)).fetchall()
        members = conn.execute("SELECT s.*, m.added_by FROM task_members m JOIN staff s ON s.email=m.staff_email "
                               "WHERE m.task_id=? ORDER BY s.name", (task_id,)).fetchall()
        people = assignable()
        owner = staff_row(t["staff_email"])
        # Delegation candidates: the owner's own team first, then everyone else the user may assign.
        team_first = sorted(people, key=lambda p: (p["manager"] != t["staff_email"], p["name"]))
        cands = candidates(t) if manage else []
        return render_template("task.html", t=t, mail=mail, events=events, manage=manage, people=team_first,
                               members=members, owner=owner, today=date.today().isoformat(), cands=cands,
                               best=recommend(cands))

    @app.route("/task/<int:task_id>/delegate", methods=["POST"])
    @login_required
    def delegate_task(task_id):
        t = load_task(task_id)
        target = request.form.get("staff_email", "").lower()
        if not can_manage(t["staff_email"]) or target not in {p["email"] for p in assignable()}:
            abort(403)
        if target != t["staff_email"] and not request.form.get("new_due"):
            page = allocation_guard(t, target, url_for("delegate_task", task_id=task_id))
            if page:
                return page
        with conn:
            apply_new_due(task_id, g.user["email"])
            delegate(conn, task_id, target, g.user["email"], keep_as_member=bool(request.form.get("stay")))
            for m in request.form.getlist("members"):
                if m.lower() in {p["email"] for p in assignable()}:
                    add_member(conn, task_id, m.lower(), g.user["email"])
        flash_ok(f"Delegated to {staff_row(target)['name']}.")
        return back(url_for("task", task_id=task_id))

    @app.route("/task/<int:task_id>/members", methods=["POST"])
    @login_required
    def task_members(task_id):
        t = load_task(task_id)
        if not can_manage(t["staff_email"]):
            abort(403)
        allowed = {p["email"] for p in assignable()}
        with conn:
            if request.form.get("remove"):
                remove_member(conn, task_id, request.form["remove"].lower(), g.user["email"])
            for m in request.form.getlist("members"):
                if m.lower() in allowed:
                    add_member(conn, task_id, m.lower(), g.user["email"])
            if request.form.get("keep") == "1":
                conn.execute("UPDATE tasks SET needs_delegation=0, updated_at=? WHERE id=?", (db.now(), task_id))
                db.log_event(conn, task_id, "kept", "manager kept the task", g.user["email"])
        return back(url_for("task", task_id=task_id))

    # ------------------------------------------------------------ organogram

    @app.route("/org")
    @login_required
    def org_chart():
        rows = active_staff()
        counts = {r["staff_email"]: r["n"] for r in conn.execute(
            "SELECT staff_email, COUNT(*) AS n FROM tasks WHERE status!='done' GROUP BY staff_email")}
        if write_path_guard is not None:
            write_path_guard("pending", pending_org)
        pending = json.loads(pending_org.read_text()) if g.user["role"] == "admin" and pending_org.exists() else None
        return render_template("org.html", tree=org.build_tree(rows), counts=counts, n=len(rows),
                               pending=pending, staff_file=str(staff_file or ""))

    @app.route("/org/template.csv")
    @login_required
    def org_template():
        template = org.demo_template_csv() if write_path_guard is not None else org.template_csv()
        return Response(template, mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=organogram-template.csv"})

    @app.route("/org/export.csv")
    @manager_required
    def org_export():
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(org.TEMPLATE_COLUMNS)
        for r in active_staff():
            w.writerow([r["name"], r["email"], r["title"], r["department"], r["manager"], r["job_description"],
                        (r["functions"] or "").replace(",", "; "), "", r["role"], "true"])
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=organogram-{date.today()}.csv"})

    @app.route("/org/import", methods=["POST"])
    @login_required
    def org_import():
        if g.user["role"] != "admin":
            abort(403)

        def validate_demo_rows(rows):
            if write_path_guard is None:
                return
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise org.OrgImportError("invalid pending organogram rows")
            from .demo import require_test_addresses
            addresses = []
            for row in rows:
                email = row.get("email")
                if email is not None and str(email).strip():
                    addresses.append(str(email).strip())
                aliases = row.get("aliases", "")
                if aliases is not None and not isinstance(aliases, str):
                    raise org.OrgImportError("invalid aliases in organogram row")
                addresses.extend(org._split(aliases or ""))
            if addresses:
                require_test_addresses(addresses)

        def validate_demo_staff(staff):
            if write_path_guard is not None:
                from .demo import require_test_addresses
                require_test_addresses(address for member in staff
                                       for address in (member.email, *member.aliases))
        if request.form.get("cancel"):
            if write_path_guard is not None:
                write_path_guard("pending", pending_org)
            pending_org.unlink(missing_ok=True)
            return redirect(url_for("org_chart"))
        if request.form.get("confirm"):
            if write_path_guard is not None:
                write_path_guard("pending", pending_org)
            if not pending_org.exists():
                return redirect(url_for("org_chart"))
            data = json.loads(pending_org.read_text())
            try:
                if not isinstance(data, dict):
                    raise org.OrgImportError("invalid pending organogram data")
                validate_demo_rows(data.get("rows"))
                if write_path_guard is not None:
                    write_path_guard("staff", staff_file)
                staff, _ = org.build_staff(data["rows"], load_staff(staff_file))
                validate_demo_staff(staff)
            except (org.OrgImportError, FileNotFoundError, ValueError) as exc:
                flash(f"Import failed: {exc}")
                return redirect(url_for("org_chart"))
            if not any(s.email == g.user["email"] and s.role == "admin" and s.active for s in staff):
                flash("Import stopped: you would lose active admin access. Keep your account active and marked admin.")
                return redirect(url_for("org_chart"))
            validate_staff_destination = None
            if write_path_guard is not None:
                write_path_guard("database", Path(cfg["database"]))
                validate_staff_destination = lambda path, *, allow_existing=True: write_path_guard(
                    "staff", path, allow_existing=allow_existing)
            backup = org.write_staff_yaml(staff, staff_file,
                                          validate_destination=validate_staff_destination)
            db.sync_staff(conn, staff)
            if on_staff_change:
                on_staff_change(staff)
            if write_path_guard is not None:
                write_path_guard("pending", pending_org)
            pending_org.unlink(missing_ok=True)
            flash_ok(f"Organogram imported: {len(staff)} staff."
                     + (f" Previous staff.yaml saved as {Path(backup).name}." if backup else ""))
            return redirect(url_for("org_chart"))

        upload = request.files.get("file")
        if not upload or not upload.filename:
            flash("Choose a CSV or Excel file.")
            return redirect(url_for("org_chart"))
        try:
            if write_path_guard is not None:
                write_path_guard("staff", staff_file)
            rows = org.read_rows(data=upload.read(), filename=upload.filename)
            validate_demo_rows(rows)
            try:
                existing = load_staff(staff_file)
            except FileNotFoundError:
                existing = []
            staff, notes = org.build_staff(rows, existing)
            validate_demo_staff(staff)
        except (org.OrgImportError, ValueError) as exc:
            flash(f"Could not read the organogram: {exc}")
            return redirect(url_for("org_chart"))
        current = {s.email: s for s in load_staff(staff_file)}
        preview = []
        for s in staff:
            old = current.get(s.email)
            change = "new" if not old else ("changed" if old.manager != s.manager or old.role != s.role
                                            or old.title != s.title or old.active != s.active else "")
            preview.append(dict(name=s.name, email=s.email, title=s.title, department=s.department,
                                manager=s.manager, role=s.role, active=s.active, change=change))
        if write_path_guard is not None:
            write_path_guard("pending", pending_org)
        pending_org.parent.mkdir(parents=True, exist_ok=True)
        pending_org.write_text(json.dumps({"filename": upload.filename, "rows": rows, "preview": preview,
                                           "notes": notes}))
        return redirect(url_for("org_chart") + "#pending")

    # ------------------------------------------------------------ mail log and export

    @app.route("/emails")
    @login_required
    def emails():
        if g.user["role"] != "admin":
            abort(403)
        rows = conn.execute("SELECT e.*, (SELECT COUNT(*) FROM tasks WHERE email_id=e.id) AS n_tasks "
                            "FROM emails e ORDER BY id DESC LIMIT 300").fetchall()
        return render_template("emails.html", rows=rows)

    @app.get("/admin/reviews")
    @login_required
    def admin_reviews():
        if g.user["role"] != "admin":
            abort(403)
        pending = conn.execute("""SELECT r.*,e.sender,e.sender_name,e.recipients,e.subject,e.body,e.received_at
            FROM admin_task_reviews r JOIN emails e ON e.id=r.email_id
            WHERE r.status='PENDING' ORDER BY r.created_at,r.id""").fetchall()
        history = conn.execute("""SELECT r.*,e.subject,e.sender,s.name AS actor_name,
            ev.selected_assignee AS decided_assignee,t.staff_email
            FROM admin_task_reviews r JOIN emails e ON e.id=r.email_id
            JOIN staff s ON s.email=r.decided_by LEFT JOIN tasks t ON t.id=r.task_id
            LEFT JOIN admin_task_review_events ev ON ev.review_id=r.id
            WHERE r.status!='PENDING' ORDER BY r.decided_at DESC,r.id DESC LIMIT 200""").fetchall()
        people = active_staff()
        return render_template("admin_reviews.html", pending=pending, history=history, people=people)

    def review_decision(review_id, assign):
        if g.user["role"] != "admin":
            abort(403)
        reason = request.form.get("reason", "").strip()
        if not reason or len(reason) > 1000:
            abort(400)
        chosen = request.form.get("staff_email", "").strip().lower() if assign else None
        if assign and request.form.get("cancel") == "1":
            return redirect(url_for("admin_reviews"))
        if assign and not chosen:
            abort(400)
        conn.execute("BEGIN IMMEDIATE")
        try:
            item = conn.execute("SELECT * FROM admin_task_reviews WHERE id=?", (review_id,)).fetchone()
            if item is None:
                abort(404)
            action = "ASSIGNED" if assign else "DISMISSED"
            if item["status"] != "PENDING":
                audit = conn.execute("SELECT action,reason,actor_email,task_id,selected_assignee FROM admin_task_review_events WHERE review_id=?",
                                      (review_id,)).fetchone()
                if (item["status"] == ("ASSIGNED" if assign else "DISMISSED")
                        and item["decision_reason"] == reason and item["decided_by"] == g.user["email"]
                        and audit is not None and audit["action"] == action and audit["reason"] == reason
                        and audit["actor_email"] == g.user["email"] and audit["task_id"] == item["task_id"]
                        and audit["selected_assignee"] == (chosen if assign else None)):
                    conn.commit()
                    return redirect(url_for("admin_reviews"))
                abort(409)
            task_id = None
            if assign:
                rows = conn.execute("SELECT * FROM staff ORDER BY email").fetchall()
                directory = Directory([Staff(name=r["name"], email=r["email"], role=r["role"],
                    title=r["title"] or "", department=r["department"] or "", job_description=r["job_description"] or "",
                    functions=[x for x in (r["functions"] or "").split(",") if x],
                    aliases=[x for x in (r["aliases"] or "").split(",") if x], manager=r["manager"] or "",
                    active=bool(r["active"])) for r in rows])
                person = directory.by_email.get(chosen)
                active = conn.execute("SELECT active FROM staff WHERE email=?", (chosen,)).fetchone()
                if active is None or not active["active"] or not eligible_for_automatic_assignment(person):
                    abort(400)
                mail_row = conn.execute("SELECT * FROM emails WHERE id=?", (item["email_id"],)).fetchone()
                mail = reconstruct_email(mail_row)
                draft = TaskDraft(item["title"], chosen, item["description"], item["priority"],
                    date.fromisoformat(item["due_date"]) if item["due_date"] else None,
                    item["due_reason"], None, "")
                confirmed_due = request.form.get("new_due")
                if confirmed_due:
                    try:
                        draft.due_date = date.fromisoformat(confirmed_due)
                    except ValueError:
                        abort(400)
                    draft.due_reason = "moved so the assignee has time"
                guard_task = {"id": None, "title": item["title"], "description": item["description"],
                              "estimated_hours": float(cfg["scheduling"].get("default_estimated_hours", 2)),
                              "due_date": (draft.due_date or cal.add_workdays(date.today(), 5)).isoformat(),
                              "suggested_email": chosen}
                page = allocation_guard(guard_task, chosen, url_for("review_assign", review_id=review_id))
                if page:
                    conn.rollback()
                    return page
                worker = Pipeline(conn, cfg, directory, None)
                task_id = worker._create_task(draft, mail, item["email_id"], administrator_review=True)
            now = db.now()
            updated = conn.execute("""UPDATE admin_task_reviews SET status=?,decision_reason=?,decided_by=?,
                decided_at=?,task_id=? WHERE id=? AND status='PENDING'""",
                ("ASSIGNED" if assign else "DISMISSED", reason, g.user["email"], now, task_id, review_id))
            if updated.rowcount != 1:
                abort(409)
            conn.execute("""INSERT INTO admin_task_review_events
                (review_id,action,actor_email,occurred_at,reason,task_id,selected_assignee)
                VALUES(?,?,?,?,?,?,?)""", (review_id, action, g.user["email"], now, reason, task_id,
                                             chosen if assign else None))
            remaining = conn.execute("SELECT 1 FROM admin_task_reviews WHERE email_id=? AND status='PENDING' LIMIT 1",
                                      (item["email_id"],)).fetchone()
            if not remaining:
                conn.execute("UPDATE emails SET recovery_state='COMPLETED',processed_at=? WHERE id=? AND recovery_state='REVIEW_REQUIRED'",
                             (now, item["email_id"]))
            conn.commit()
            return redirect(url_for("admin_reviews"))
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise

    @app.post("/admin/reviews/<int:review_id>/assign")
    @login_required
    def review_assign(review_id):
        return review_decision(review_id, True)

    @app.post("/admin/reviews/<int:review_id>/dismiss")
    @login_required
    def review_dismiss(review_id):
        return review_decision(review_id, False)

    @app.route("/export.csv")
    @login_required
    def export():
        rows = tasks_query(f"t.staff_email IN ({in_clause(g.visible)})", tuple(g.visible), "t.staff_email, t.due_date")
        buf = io.StringIO()
        w = csv.writer(buf)
        cols = ["id", "staff_name", "staff_email", "member_names", "title", "priority", "status", "estimated_hours",
                "created_at", "planned_start", "due_date", "due_source", "completed_at", "requester", "at_risk",
                "needs_delegation", "delegated_by"]
        w.writerow(cols)
        for r in rows:
            w.writerow([r[c] for c in cols])
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=tasks-{date.today()}.csv"})

    @app.template_filter("short")
    def short(value, n=16):
        return (value or "")[:n]

    @app.template_filter("nice_date")
    def nice_date(value):
        if not value:
            return ""
        try:
            return datetime.fromisoformat(str(value)).strftime("%a %d %b")
        except ValueError:
            return value

    return app
