from csrf_helpers import csrf_post
from io import BytesIO
from pathlib import Path
import sqlite3
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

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


class RenderedForms(HTMLParser):
    def __init__(self, document):
        super().__init__()
        self.forms = []
        self.current = None
        self.feed(document.decode())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.current = {"action": attrs.get("action"), "fields": {}}
        elif tag == "input" and self.current is not None and attrs.get("name"):
            self.current["fields"].setdefault(attrs["name"], []).append(attrs.get("value", ""))

    def handle_endtag(self, tag):
        if tag == "form" and self.current is not None:
            self.forms.append(self.current)
            self.current = None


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


def add_review(conn, tid):
    task = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    with conn:
        conn.execute("UPDATE emails SET recovery_state='REVIEW_REQUIRED',processed_at=NULL WHERE id=?", (task["email_id"],))
    with conn:
        review_id = conn.execute("""INSERT INTO admin_task_reviews(email_id,item_key,title,description,priority,
        unresolved_reason,created_at) VALUES(?,?,?,?,?,?,?)""",
        (task["email_id"], "a" * 64, task["title"], task["description"] or "", task["priority"],
         "No unique owner was identified.", db.now())).lastrowid
    return review_id


def test_admin_review_assigns_once_and_records_audit(env):
    c, conn, tid = env
    review_id = add_review(conn, tid)
    email = owner(conn, tid)["staff_email"]
    login(c, "ceo@avemel.com")
    page = c.get("/admin/reviews")
    assert page.status_code == 200 and b"No unique owner was identified" in page.data
    reason = "Confirmed the appropriate owner."
    response = csrf_post(c, f"/admin/reviews/{review_id}/assign",
                         data={"staff_email": email, "reason": reason, "override": "1"})
    assert response.status_code == 302
    row = conn.execute("SELECT status,decision_reason,decided_by,task_id FROM admin_task_reviews WHERE id=?",
                       (review_id,)).fetchone()
    assert row["status"] == "ASSIGNED" and row["decision_reason"] == reason
    assert row["decided_by"] == "ceo@avemel.com" and row["task_id"] is not None
    event = conn.execute("SELECT selected_assignee FROM admin_task_review_events WHERE review_id=?", (review_id,)).fetchone()
    assert event["selected_assignee"] == email
    assert conn.execute("SELECT count(*) FROM admin_task_review_events WHERE review_id=?", (review_id,)).fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM admin_task_review_events WHERE review_id=?", (review_id,))
    conn.rollback()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE admin_task_review_events SET reason='altered' WHERE review_id=?", (review_id,))
    conn.rollback()
    before = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    assert csrf_post(c, f"/admin/reviews/{review_id}/assign",
                     data={"staff_email": email, "reason": reason}).status_code == 302
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == before
    assert csrf_post(c, f"/admin/reviews/{review_id}/dismiss",
                     data={"reason": reason}).status_code == 409


def test_review_decision_requires_admin_reason_and_csrf(env):
    c, conn, tid = env
    review_id = add_review(conn, tid)
    assert c.get("/admin/reviews").status_code == 302
    login(c, "naledi@avemel.com")
    assert c.get("/admin/reviews").status_code == 403
    assert csrf_post(c, f"/admin/reviews/{review_id}/dismiss", data={"reason": "No longer needed"}).status_code == 403
    login(c, "ceo@avemel.com")
    assert c.post(f"/admin/reviews/{review_id}/dismiss", data={"reason": "No longer needed"}).status_code == 400
    assert csrf_post(c, f"/admin/reviews/{review_id}/dismiss", data={"reason": "  "}).status_code == 400


def test_admin_review_dismissal_closes_email_only_after_last_item(env):
    c, conn, tid = env
    one = add_review(conn, tid)
    task = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    two = conn.execute("""INSERT INTO admin_task_reviews(email_id,item_key,title,priority,unresolved_reason,created_at)
        VALUES(?,?,?,?,?,?)""", (task["email_id"], "b" * 64, "Second request", "normal", "Ambiguous", db.now())).lastrowid
    with conn:
        conn.execute("UPDATE emails SET recovery_state='REVIEW_REQUIRED',processed_at=NULL WHERE id=?", (task["email_id"],))
    login(c, "ceo@avemel.com")
    assert csrf_post(c, f"/admin/reviews/{one}/dismiss", data={"reason": "Duplicate"}).status_code == 302
    assert conn.execute("SELECT recovery_state FROM emails WHERE id=?", (task["email_id"],)).fetchone()[0] == "REVIEW_REQUIRED"
    assert csrf_post(c, f"/admin/reviews/{two}/dismiss", data={"reason": "Out of scope"}).status_code == 302
    assert conn.execute("SELECT recovery_state FROM emails WHERE id=?", (task["email_id"],)).fetchone()[0] == "COMPLETED"


def test_admin_cannot_assign_inactive_review_assignee(env):
    c, conn, tid = env
    review_id = add_review(conn, tid)
    login(c, "ceo@avemel.com")
    with conn:
        conn.execute("UPDATE staff SET active=0 WHERE email='sipho@avemel.com'")
    result = csrf_post(c, f"/admin/reviews/{review_id}/assign",
                       data={"staff_email": "sipho@avemel.com", "reason": "Reviewed assignment"})
    assert result.status_code == 400
    assert conn.execute("SELECT status FROM admin_task_reviews WHERE id=?", (review_id,)).fetchone()[0] == "PENDING"


@pytest.mark.parametrize("second_action,second_assignee", [
    ("assign", "sipho@avemel.com"), ("assign", "lindiwe@avemel.com"),
    ("dismiss", "sipho@avemel.com")])
def test_concurrent_admin_review_decisions_are_serialized(env, tmp_path, second_action, second_assignee):
    c, conn, tid = env
    review_id = add_review(conn, tid)
    before_tasks = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
    db_path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["environment"] = "development"
    cfg["database"] = str(db_path)
    cfg["auth"] = {"microsoft": False, "password_login": True}
    staff, _ = build_staff(read_rows(ROOT / "organogram.example.csv"))
    for person in staff:
        person.active = True
    barrier = Barrier(2)
    def decide(action, assignee):
        connection = db.connect(str(db_path), initialize=False)
        try:
            client = create_app(cfg, connection, staff_file=tmp_path / f"{action}.yaml").test_client()
            login(client, "ceo@avemel.com")
            barrier.wait(timeout=10)
            response = csrf_post(client, f"/admin/reviews/{review_id}/{action}",
                data={"staff_email": assignee, "reason": "Concurrent synthetic review", "override": "1"})
            return response.status_code
        finally:
            connection.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(decide, "assign", "sipho@avemel.com")
        two = pool.submit(decide, second_action, second_assignee)
        statuses = sorted((one.result(timeout=30), two.result(timeout=30)))
    assert statuses == ([302, 302] if second_action == "assign" and second_assignee == "sipho@avemel.com"
                        else [302, 409])
    assert conn.execute("SELECT status FROM admin_task_reviews WHERE id=?", (review_id,)).fetchone()[0] in {"ASSIGNED", "DISMISSED"}
    assert conn.execute("SELECT count(*) FROM admin_task_review_events WHERE review_id=?", (review_id,)).fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] - before_tasks == (
        1 if conn.execute("SELECT status FROM admin_task_reviews WHERE id=?", (review_id,)).fetchone()[0] == "ASSIGNED" else 0)
    assert conn.execute("SELECT count(*) FROM tasks WHERE id=(SELECT task_id FROM admin_task_reviews WHERE id=?)",
                        (review_id,)).fetchone()[0] == (1 if conn.execute(
                            "SELECT status FROM admin_task_reviews WHERE id=?", (review_id,)).fetchone()[0] == "ASSIGNED" else 0)


def test_review_assignment_workload_confirmation_and_cancel(env):
    c, conn, tid = env
    review_id = add_review(conn, tid)
    # Force the assignee to have no capacity before the task due date.
    with conn:
        conn.execute("UPDATE admin_task_reviews SET due_date=? WHERE id=?", ("2026-12-11", review_id))
        conn.execute("INSERT INTO tasks(staff_email,title,priority,status,estimated_hours,created_at,planned_start,due_date) "
                     "VALUES('sipho@avemel.com','Synthetic load','normal','open',200,?,?,?)",
                     (db.now(), "2026-12-01", "2026-12-11"))
    login(c, "ceo@avemel.com")
    reason = "Approved after workload review"
    response = csrf_post(c, f"/admin/reviews/{review_id}/assign",
                         data={"staff_email": "sipho@avemel.com", "reason": reason})
    assert response.status_code == 200
    assert b"Workload clash" in response.data
    forms = RenderedForms(response.data).forms
    for form in forms:
        if "staff_email" in form["fields"]:
            assert len(form["fields"]["staff_email"]) == 1
    assert b'name="reason" value="Approved after workload review"' in response.data
    assert b'name="staff_email" value="sipho@avemel.com"' in response.data
    assert b'name="csrf_token"' in response.data
    assert conn.execute("SELECT status FROM admin_task_reviews WHERE id=?", (review_id,)).fetchone()[0] == "PENDING"
    cancel_form = next(form for form in forms if "cancel" in form["fields"])
    assert csrf_post(c, cancel_form["action"], data={k: v[-1] for k, v in cancel_form["fields"].items()}).status_code == 302
    assert conn.execute("SELECT status FROM admin_task_reviews WHERE id=?", (review_id,)).fetchone()[0] == "PENDING"
    override_form = next(form for form in forms if "override" in form["fields"])
    assert csrf_post(c, override_form["action"], data={k: v[-1] for k, v in override_form["fields"].items()}).status_code == 302
    review = conn.execute("SELECT status,decision_reason,decided_by,task_id FROM admin_task_reviews WHERE id=?",
                          (review_id,)).fetchone()
    assert review["status"] == "ASSIGNED" and review["decision_reason"] == reason
    assert review["decided_by"] == "ceo@avemel.com" and review["task_id"]
    assert conn.execute("SELECT count(*) FROM admin_task_review_events WHERE review_id=?", (review_id,)).fetchone()[0] == 1


def test_review_alternative_rendered_form_assigns_selected_person(env):
    c, conn, tid = env
    review_id = add_review(conn, tid)
    with conn:
        conn.execute("UPDATE admin_task_reviews SET due_date=? WHERE id=?", ("2026-12-11", review_id))
        conn.execute("INSERT INTO tasks(staff_email,title,priority,status,estimated_hours,created_at,planned_start,due_date) "
                     "VALUES('sipho@avemel.com','Synthetic load','normal','open',40,?,?,?)",
                     (db.now(), "2026-12-01", "2026-12-11"))
    login(c, "ceo@avemel.com")
    initial = csrf_post(c, f"/admin/reviews/{review_id}/assign",
                        data={"staff_email": "sipho@avemel.com", "reason": "Use alternative"})
    forms = RenderedForms(initial.data).forms
    alternative = next(form for form in forms if form["fields"].get("staff_email", [None])[0] != "sipho@avemel.com"
                       and "staff_email" in form["fields"])
    fields = {key: values[-1] for key, values in alternative["fields"].items()}
    assert fields["reason"] == "Use alternative"
    assert csrf_post(c, alternative["action"], data=fields).status_code == 302
    review = conn.execute("SELECT task_id FROM admin_task_reviews WHERE id=?", (review_id,)).fetchone()
    assigned = conn.execute("SELECT staff_email FROM tasks WHERE id=?", (review["task_id"],)).fetchone()[0]
    assert assigned == fields["staff_email"]


def test_review_revised_deadline_rendered_form_is_applied(env):
    from datetime import date, timedelta
    c, conn, tid = env
    review_id = add_review(conn, tid)
    due = (date.today() + timedelta(days=7)).isoformat()
    with conn:
        conn.execute("UPDATE admin_task_reviews SET due_date=? WHERE id=?", (due, review_id))
        conn.execute("INSERT INTO tasks(staff_email,title,priority,status,estimated_hours,created_at,planned_start,due_date) "
                     "VALUES('sipho@avemel.com','Synthetic load','normal','open',200,?,?,?)",
                     (db.now(), date.today().isoformat(), due))
    login(c, "ceo@avemel.com")
    initial = csrf_post(c, f"/admin/reviews/{review_id}/assign",
                        data={"staff_email": "sipho@avemel.com", "reason": "Move deadline"})
    forms = RenderedForms(initial.data).forms
    due_form = next(form for form in forms if "new_due" in form["fields"])
    fields = {key: values[-1] for key, values in due_form["fields"].items()}
    assert csrf_post(c, due_form["action"], data=fields).status_code == 302
    task_id = conn.execute("SELECT task_id FROM admin_task_reviews WHERE id=?", (review_id,)).fetchone()[0]
    task = conn.execute("SELECT staff_email,due_date,due_reason FROM tasks WHERE id=?", (task_id,)).fetchone()
    assert task["staff_email"] == "sipho@avemel.com"
    assert task["due_date"] == fields["new_due"]
    assert task["due_reason"] == "moved so the assignee has time"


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
    forms = RenderedForms(r.data).forms
    due_form = next(form for form in forms if "new_due" in form["fields"])
    fields = {key: values[-1] for key, values in due_form["fields"].items()}
    new_due = fields["new_due"]
    assert fields["staff_email"] == "sipho@avemel.com"
    csrf_post(c, due_form["action"], data=fields)
    t = conn.execute("SELECT staff_email, due_date FROM tasks WHERE id=?", (tid,)).fetchone()
    assert tuple(t) == ("sipho@avemel.com", new_due)


def test_review_assignment_retry_survives_later_task_delegation(env):
    c, conn, tid = env
    review_id = add_review(conn, tid)
    login(c, "ceo@avemel.com")
    reason = "Original administrator decision"
    form = {"staff_email": "sipho@avemel.com", "reason": reason, "override": "1"}
    assert csrf_post(c, f"/admin/reviews/{review_id}/assign", data=form).status_code == 302
    assigned = conn.execute("SELECT task_id FROM admin_task_reviews WHERE id=?", (review_id,)).fetchone()[0]
    # Later delegation changes the owner; the immutable decision stays in review/audit data.
    db_path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    conn2 = db.connect(str(db_path), initialize=False)
    try:
        with conn2:
            from mailtracker.web import delegate
            delegate(conn2, assigned, "johan@avemel.com", "ceo@avemel.com", keep_as_member=False)
        conn2.close()
        assert csrf_post(c, f"/admin/reviews/{review_id}/assign", data=form).status_code == 302
        conn3 = db.connect(str(db_path), initialize=False)
        record = conn3.execute("SELECT status,decision_reason,decided_by,task_id FROM admin_task_reviews WHERE id=?",
                               (review_id,)).fetchone()
        assert tuple(record) == ("ASSIGNED", reason, "ceo@avemel.com", assigned)
        assert conn3.execute("SELECT selected_assignee FROM admin_task_review_events WHERE review_id=?",
                             (review_id,)).fetchone()[0] == "sipho@avemel.com"
        count_before_conflict = conn3.execute("SELECT count(*) FROM tasks").fetchone()[0]
        assert csrf_post(c, f"/admin/reviews/{review_id}/assign",
                         data={"staff_email": "lindiwe@avemel.com", "reason": reason,
                               "override": "1"}).status_code == 409
        assert conn3.execute("SELECT count(*) FROM tasks").fetchone()[0] == count_before_conflict
        assert conn3.execute("SELECT count(*) FROM admin_task_review_events WHERE review_id=?", (review_id,)).fetchone()[0] == 1
        history = c.get("/admin/reviews")
        assert b"decided: sipho@avemel.com" in history.data
        conn3.close()
    finally:
        conn2.close()
