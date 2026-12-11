from csrf_helpers import csrf_post
from datetime import date, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest
from werkzeug.security import generate_password_hash

from mailtracker import db
from mailtracker.capacity import availability
from mailtracker.classifier import Directory, RuleClassifier
from mailtracker.config import load_config
from mailtracker.org import build_staff, read_rows
from mailtracker.pipeline import Pipeline
from mailtracker.presence import sync_out_of_office
from mailtracker.web import create_app

from test_tracker import make

ROOT = Path(__file__).resolve().parent.parent
TODAY = date.today()
NOW = format_datetime(datetime.now().astimezone())


@pytest.fixture
def p(tmp_path):
    staff, _ = build_staff(read_rows(ROOT / "organogram.example.csv"))
    for person in staff:
        person.active = True
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["environment"] = "development"
    cfg["database"] = str(tmp_path / "t.db")
    cfg["auth"] = {"microsoft": False, "password_login": True}
    conn = db.connect(cfg["database"])
    db.sync_staff(conn, staff)
    d = Directory(staff)
    pl = Pipeline(conn, cfg, d, RuleClassifier(d))
    pl.cfg = cfg
    return pl


def leave(p, email, start, end, source="manual"):
    with p.conn:
        p.conn.execute("INSERT INTO leave(staff_email, start_date, end_date, source) VALUES (?,?,?,?)",
                       (email, start.isoformat(), end.isoformat() if end else None, source))


def test_leave_removes_capacity(p):
    due = p.cal.add_workdays(TODAY, 4)
    before = availability(p.conn, "sipho@avemel.com", 1, due, p.cal).capacity
    leave(p, "sipho@avemel.com", TODAY, TODAY + timedelta(days=30))
    a = availability(p.conn, "sipho@avemel.com", 1, due, p.cal)
    assert before > 0 and a.capacity == 0 and not a.fits and a.away_until


def test_work_for_someone_on_leave_goes_to_manager_even_from_their_boss(p):
    leave(p, "lindiwe@avemel.com", TODAY - timedelta(days=1), TODAY + timedelta(days=20))
    [tid] = p.ingest_raw(make("kabelo@avemel.com", "lindiwe@avemel.com", "Order tiles", "Please order the tiles.", date_=NOW))
    t = p.conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    assert t["staff_email"] == "kabelo@avemel.com" and t["needs_delegation"] == 1
    assert "on leave until" in t["allocation_note"]


def test_manager_on_leave_also_routes_up(p):
    leave(p, "naledi@avemel.com", TODAY - timedelta(days=1), TODAY + timedelta(days=20))
    [tid] = p.ingest_raw(make("c@x.com", "naledi@avemel.com", "Budget", "Please approve the budget.", date_=NOW))
    assert p.conn.execute("SELECT staff_email FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "ceo@avemel.com"


def ooo_mock(settings, calls):
    def handler(req):
        calls.append(req.method)
        if "oauth2" in str(req.url):
            return httpx.Response(200, json={"access_token": "t"})
        box = req.url.path.split("/users/")[1].split("/")[0]
        if box not in settings:
            return httpx.Response(403)
        return httpx.Response(200, json=settings[box])
    return httpx.MockTransport(handler)


def test_outlook_out_of_office_becomes_leave_and_clears(p, monkeypatch):
    monkeypatch.setenv("GRAPH_CLIENT_SECRET", "x")
    g = {**p.cfg["graph"], "tenant_id": "t", "client_id": "c"}
    start, end = TODAY + timedelta(days=2), TODAY + timedelta(days=9)
    settings = {"sipho@avemel.com": {"status": "scheduled",
                                     "scheduledStartDateTime": {"dateTime": f"{start}T00:00:00", "timeZone": "UTC"},
                                     "scheduledEndDateTime": {"dateTime": f"{end}T00:00:00", "timeZone": "UTC"}},
                "priya@avemel.com": {"status": "alwaysEnabled"},
                "johan@avemel.com": {"status": "disabled"}}
    calls = []
    res = sync_out_of_office(p.conn, g, list(settings) + ["kabelo@avemel.com"], transport=ooo_mock(settings, calls))
    assert sorted(res["away"]) == ["priya@avemel.com", "sipho@avemel.com"] and res["skipped"] == ["kabelo@avemel.com"]
    rows = {r["staff_email"]: (r["start_date"], r["end_date"]) for r in p.conn.execute("SELECT * FROM leave")}
    assert rows["sipho@avemel.com"] == (start.isoformat(), end.isoformat()) and rows["priya@avemel.com"][1] is None
    assert set(calls) <= {"GET", "POST"}
    settings["priya@avemel.com"] = {"status": "disabled"}
    sync_out_of_office(p.conn, g, ["priya@avemel.com"], transport=ooo_mock(settings, []))
    assert not p.conn.execute("SELECT 1 FROM leave WHERE staff_email='priya@avemel.com'").fetchone()


def test_staff_book_own_leave_and_manager_sees_cover_needed(p):
    with p.conn:
        for e in ("lindiwe@avemel.com", "kabelo@avemel.com"):
            p.conn.execute("INSERT INTO users VALUES (?,?)", (e, generate_password_hash("pw123456")))
    [tid] = p.ingest_raw(make("kabelo@avemel.com", "lindiwe@avemel.com", "Photos", "Please send site photos by next week.", date_=NOW))
    c = create_app(p.cfg, p.conn).test_client()
    csrf_post(c, "/login", data={"email": "lindiwe@avemel.com", "password": "pw123456"})
    r = csrf_post(c, "/staff/lindiwe@avemel.com/leave", data={"start_date": TODAY.isoformat(),
                                                       "end_date": (TODAY + timedelta(days=14)).isoformat(),
                                                       "reason": "Annual leave"})
    assert r.status_code == 302
    assert csrf_post(c, "/staff/kabelo@avemel.com/leave", data={"start_date": TODAY.isoformat()}).status_code == 403
    csrf_post(c, "/logout")
    csrf_post(c, "/login", data={"email": "kabelo@avemel.com", "password": "pw123456"})
    page = c.get("/dashboard").data
    assert b"Cover needed" in page and b"Photos" in page and b"Annual leave" in page
    assert b"on leave until" in c.get("/team").data
