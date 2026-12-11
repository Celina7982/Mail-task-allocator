from csrf_helpers import csrf_post
from io import BytesIO
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

from mailtracker import db
from mailtracker.classifier import Directory, RuleClassifier
from mailtracker.config import load_config
from mailtracker.org import build_staff, read_rows
from mailtracker.org import template_csv
from mailtracker.pipeline import Pipeline
from mailtracker.web import create_app

from test_tracker import make

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def env(tmp_path):
    staff, _ = build_staff(read_rows(ROOT / "organogram.example.csv"))
    # Test accounts must be active because production login correctly rejects inactive staff.
    for person in staff:
        person.active = True
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["environment"] = "development"
    cfg["database"] = str(tmp_path / "t.db")
    cfg["routing"]["mode"] = "manager"
    cfg["auth"] = {"microsoft": False, "password_login": True}
    conn = db.connect(cfg["database"])
    db.sync_staff(conn, staff)
    with conn:
        for s in staff:
            conn.execute("INSERT INTO users VALUES (?,?)", (s.email, generate_password_hash("pw123456")))
    d = Directory(staff)
    p = Pipeline(conn, cfg, d, RuleClassifier(d))
    [tid] = p.ingest_raw(make("c@client.com", "accounts@avemel.com", "Invoice", "Please resend the invoice."))
    app = create_app(cfg, conn, staff_file=tmp_path / "staff.yaml")
    app.testing = True
    return app.test_client(), conn, tid


def login(c, email):
    csrf_post(c, "/logout")
    assert csrf_post(c, "/login", data={"email": email, "password": "pw123456"}).status_code == 302


def owner(conn, tid):
    return conn.execute("SELECT staff_email, needs_delegation FROM tasks WHERE id=?", (tid,)).fetchone()


def test_manager_delegates_within_team_only(env):
    c, conn, tid = env
    login(c, "naledi@avemel.com")
    assert b"Awaiting allocation" in c.get("/staff/naledi@avemel.com").data
    assert b"Awaiting allocation" in c.get("/dashboard").data
    assert csrf_post(c, f"/task/{tid}/delegate", data={"staff_email": "johan@avemel.com"}).status_code == 403
    assert csrf_post(c, f"/task/{tid}/delegate", data={"staff_email": "sipho@avemel.com", "stay": "1"}).status_code == 302
    assert tuple(owner(conn, tid)) == ("sipho@avemel.com", 0)
    assert conn.execute("SELECT staff_email FROM task_members WHERE task_id=?", (tid,)).fetchone()[0] == "naledi@avemel.com"


def test_admin_can_edit_and_assign_anyone(env):
    c, conn, tid = env
    login(c, "ceo@avemel.com")
    r = csrf_post(c, f"/task/{tid}", data={"title": "Resend October invoice", "status": "open",
                                     "staff_email": "lindiwe@avemel.com", "priority": "high"})
    assert r.status_code == 302
    t = conn.execute("SELECT staff_email, title, priority FROM tasks WHERE id=?", (tid,)).fetchone()
    assert tuple(t) == ("lindiwe@avemel.com", "Resend October invoice", "high")
    r = csrf_post(c, "/tasks/new", data={"title": "Board pack", "staff_email": "naledi@avemel.com",
                                   "members": ["sipho@avemel.com", "priya@avemel.com"]})
    assert r.status_code == 302
    new_id = conn.execute("SELECT id FROM tasks WHERE title='Board pack'").fetchone()[0]
    assert conn.execute("SELECT COUNT(*) FROM task_members WHERE task_id=?", (new_id,)).fetchone()[0] == 2


def test_team_member_sees_task_but_cannot_manage(env):
    c, conn, tid = env
    login(c, "ceo@avemel.com")
    csrf_post(c, f"/task/{tid}/members", data={"members": ["priya@avemel.com"]})
    login(c, "priya@avemel.com")
    assert c.get(f"/task/{tid}").status_code == 200
    assert b"Team tasks" in c.get("/staff/priya@avemel.com").data
    assert csrf_post(c, f"/task/{tid}/delegate", data={"staff_email": "priya@avemel.com"}).status_code == 403
    assert csrf_post(c, f"/task/{tid}", data={"status": "in_progress", "title": "hacked"}).status_code == 302
    t = conn.execute("SELECT status, title FROM tasks WHERE id=?", (tid,)).fetchone()
    assert tuple(t) == ("in_progress", "Invoice")
    assert c.get("/dashboard").status_code == 403 and c.get("/tasks/new").status_code == 403


def test_only_admin_imports_organogram(env):
    c, conn, tid = env
    login(c, "thandi@avemel.com")
    assert csrf_post(c, "/org/import", data={"cancel": "1"}).status_code == 403
    assert c.get("/org").status_code == 200


def test_production_organogram_template_remains_unchanged(env):
    c, _, _ = env
    login(c, "ceo@avemel.com")
    response = c.get("/org/template.csv")
    assert response.status_code == 200
    expected_pre_b45_template = (
        "name,email,title,department,manager,job_description,functions,aliases,role,active\r\n"
        "Ave Naidu,ceo@avemel.com,Chief Executive Officer,Executive,,Company leadership and approvals,"
        "strategy; approval,,admin,true\r\n"
        "Thandi Mokoena,thandi@avemel.com,Operations Manager,Operations,ceo@avemel.com,"
        "Runs project delivery and site teams,operations; project; site,,,true\r\n"
        'Sipho Dlamini,sipho@avemel.com,Accountant,Finance,Thandi Mokoena,"Invoicing, payments and payroll",'
        "invoice; payment; payroll,accounts@avemel.com,,true\r\n"
    )
    assert response.get_data(as_text=True) == expected_pre_b45_template


def test_admin_cannot_deactivate_self_in_organogram_import(env):
    c, conn, _ = env
    login(c, "ceo@avemel.com")
    staff_file = Path(conn.execute("PRAGMA database_list").fetchone()[2]).with_name("staff.yaml")
    staff_file.write_text(
        "staff:\n- name: CEO\n  email: ceo@avemel.com\n  role: admin\n  active: true\n",
        encoding="utf-8",
    )
    original = staff_file.read_bytes()
    upload = b"name,email,role,active\nCEO,ceo@avemel.com,admin,false\n"

    preview = csrf_post(c, "/org/import", data={"file": (BytesIO(upload), "staff.csv")})
    assert preview.status_code == 302
    result = csrf_post(c, "/org/import", data={"confirm": "1"}, follow_redirects=True)

    assert b"lose active admin access" in result.data
    assert conn.execute("SELECT active FROM staff WHERE email='ceo@avemel.com'").fetchone()[0] == 1
    assert staff_file.read_bytes() == original


def test_inactive_staff_cannot_log_in(env):
    c, conn, _ = env
    with conn:
        conn.execute("UPDATE staff SET active=0 WHERE email=?", ("priya@avemel.com",))
    response = csrf_post(c, "/login", data={"email": "priya@avemel.com", "password": "pw123456"})
    assert response.status_code == 200
    assert b"Wrong email or password." in response.data


def overload(conn, email, hours=200):
    """Give someone a big open task due in a week so they have no free time."""
    from datetime import date, timedelta
    due = (date.today() + timedelta(days=7)).isoformat()
    with conn:
        conn.execute("INSERT INTO tasks(staff_email, title, status, estimated_hours, created_at, planned_start, "
                     "due_date) VALUES (?,?,?,?,?,?,?)", (email, "Big job", "open", hours, date.today().isoformat(),
                                                           date.today().isoformat(), due))


def test_allocating_to_overloaded_person_needs_confirmation(env):
    c, conn, tid = env
    overload(conn, "sipho@avemel.com")
    login(c, "naledi@avemel.com")
    page = c.get(f"/task/{tid}").data
    assert "⚠ Accounts Example".encode() in page
    r = csrf_post(c, f"/task/{tid}/delegate", data={"staff_email": "sipho@avemel.com"})
    assert r.status_code == 200 and b"Workload clash" in r.data
    assert owner(conn, tid)[0] == "naledi@avemel.com"            # nothing changed yet
    r = csrf_post(c, f"/task/{tid}/delegate", data={"staff_email": "sipho@avemel.com", "override": "1"})
    assert r.status_code == 302 and owner(conn, tid)[0] == "sipho@avemel.com"


def test_clash_can_move_due_date_instead(env):
    c, conn, tid = env
    overload(conn, "sipho@avemel.com", hours=40)
    login(c, "naledi@avemel.com")
    r = csrf_post(c, f"/task/{tid}/delegate", data={"staff_email": "sipho@avemel.com"})
    assert b"move the due date" in r.data
    import re
    new_due = re.search(rb'name="new_due" value="([0-9-]+)"', r.data).group(1).decode()
    csrf_post(c, f"/task/{tid}/delegate", data={"staff_email": "sipho@avemel.com", "new_due": new_due})
    t = conn.execute("SELECT staff_email, due_date FROM tasks WHERE id=?", (tid,)).fetchone()
    assert tuple(t) == ("sipho@avemel.com", new_due)
