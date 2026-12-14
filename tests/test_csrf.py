"""Real CSRF validation, browser forms and permissions, entirely offline."""
from copy import deepcopy
from dataclasses import asdict
from html.parser import HTMLParser
from io import BytesIO

import pytest
import yaml
from itsdangerous.timed import TimestampSigner
from werkzeug.security import generate_password_hash

from mailtracker import db
from mailtracker.config import Staff, load_config
from mailtracker.web import create_app


class Forms(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.forms = []
        self.current = None
        self.feed(response.get_data(as_text=True))

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.current = {"method": attrs.get("method", "get").lower(), "inputs": []}
        elif tag == "input" and self.current is not None:
            self.current["inputs"].append(attrs)

    def handle_endtag(self, tag):
        if tag == "form" and self.current is not None:
            self.forms.append(self.current)
            self.current = None


def token(client, page="/login"):
    response = client.get(page)
    assert response.status_code == 200
    return next(field["value"] for form in Forms(response).forms for field in form["inputs"]
                if field.get("name") == "csrf_token")


@pytest.fixture
def web(tmp_path):
    cfg = deepcopy(load_config(tmp_path / "absent.yaml"))
    cfg["database"] = str(tmp_path / "csrf.db")
    cfg["auth"] = {"microsoft": False, "password_login": True}
    cfg["ai"]["enabled"] = False
    cfg["routing"]["mode"] = "direct"
    staff = [Staff(name="Admin", email="admin@example.test", role="admin"),
             Staff(name="Manager", email="manager@example.test", role="manager"),
             Staff(name="Staff", email="staff@example.test", manager="manager@example.test")]
    staff_file = tmp_path / "staff.yaml"
    staff_file.write_text(yaml.safe_dump({"staff": [asdict(s) for s in staff]}))
    conn = db.connect(cfg["database"])
    db.sync_staff(conn, staff)
    with conn:
        conn.execute("INSERT INTO users VALUES (?,?)", (staff[0].email, generate_password_hash("password123")))
        tid = conn.execute("INSERT INTO tasks(staff_email,title,created_at,due_date) VALUES (?,?,?,?)",
                           (staff[2].email, "Original", db.now(), "2099-01-01")).lastrowid
        db.log_event(conn, tid, "created")
        lid = conn.execute("INSERT INTO leave(staff_email,start_date,end_date) VALUES (?,?,?)",
                           (staff[2].email, "2099-02-01", "2099-02-03")).lastrowid
    app = create_app(cfg, conn, staff_file=staff_file)
    app.testing = True
    client = app.test_client()
    with client.session_transaction() as session:
        session["user"] = staff[0].email
    yield app, client, conn, tid, lid, tmp_path, staff_file
    conn.close()


def actions(tid, lid):
    return {
        "/login": {"email": "admin@example.test", "password": "password123"},
        "/logout": {},
        "/tasks/new": {"title": "Forged", "staff_email": "staff@example.test"},
        f"/task/{tid}": {"status": "done", "title": "Forged"},
        f"/task/{tid}/delegate": {"staff_email": "manager@example.test"},
        f"/task/{tid}/members": {"members": "manager@example.test"},
        "/staff/staff@example.test/leave": {"start_date": "2099-03-01"},
        f"/leave/{lid}/delete": {},
        "/org/import": {"cancel": "1"},
        "/admin/reviews/1/assign": {"staff_email": "staff@example.test", "reason": "Review"},
        "/admin/reviews/1/dismiss": {"reason": "Review"},
    }


@pytest.mark.parametrize("action", range(11))
@pytest.mark.parametrize("bad_token", [None, "invalid-token-do-not-reflect"])
def test_all_post_actions_reject_missing_or_invalid_tokens_without_changes(web, action, bad_token):
    app, client, conn, tid, lid, root, staff_file = web
    expected = {"/login", "/logout", "/tasks/new", "/task/<int:task_id>",
                "/task/<int:task_id>/delegate", "/task/<int:task_id>/members",
                "/staff/<email>/leave", "/leave/<int:leave_id>/delete", "/org/import",
                "/admin/reviews/<int:review_id>/assign", "/admin/reviews/<int:review_id>/dismiss"}
    assert {rule.rule for rule in app.url_map.iter_rules() if "POST" in rule.methods} == expected
    before = list(conn.iterdump())
    staff_before = staff_file.read_bytes()
    pending = root / "org_import_pending.json"
    pending.write_text('{"preview": [], "rows": []}')
    url, data = list(actions(tid, lid).items())[action]
    if bad_token is not None:
        token(client)  # a real session token exists; the submitted signature is invalid
        data = {**data, "csrf_token": bad_token}
    response = client.post(url, data=data)
    assert response.status_code == 400
    assert b"Reload the page" in response.data
    assert b"invalid-token-do-not-reflect" not in response.data
    assert list(conn.iterdump()) == before
    assert staff_file.read_bytes() == staff_before
    assert pending.exists()
    with client.session_transaction() as session:
        assert session["user"] == "admin@example.test"


def test_valid_tokens_allow_each_task_leave_and_logout_action(web):
    _, client, conn, tid, lid, _, _ = web
    csrf = token(client)
    for url, data in list(actions(tid, lid).items())[2:8]:
        response = client.post(url, data={**data, "csrf_token": csrf})
        assert response.status_code == 302, (url, response.status_code)
    assert conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "done"
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2
    assert not conn.execute("SELECT 1 FROM leave WHERE id=?", (lid,)).fetchone()
    assert client.post("/logout", data={"csrf_token": csrf}).status_code == 302
    with client.session_transaction() as session:
        assert "user" not in session


def test_get_logout_cannot_clear_session(web):
    _, client, _, _, _, _, _ = web
    assert client.get("/logout").status_code == 405
    with client.session_transaction() as session:
        assert session["user"] == "admin@example.test"


def test_tokens_cannot_be_reused_from_another_session(web):
    app, client, _, tid, _, _, _ = web
    stolen = token(client)
    other = app.test_client()
    with other.session_transaction() as session:
        session["user"] = "admin@example.test"
    token(other)
    assert other.post(f"/task/{tid}", data={"status": "done", "csrf_token": stolen}).status_code == 400


def test_login_rotates_session_token_and_preserves_password_login(web):
    _, client, _, tid, _, _, _ = web
    old_token = token(client)
    assert client.post("/login", data={"email": "admin@example.test", "password": "password123",
                                      "csrf_token": old_token}).status_code == 302
    assert client.post(f"/task/{tid}", data={"csrf_token": old_token}).status_code == 400
    new_token = token(client, f"/task/{tid}")
    assert client.post(f"/task/{tid}", data={"status": "done", "csrf_token": new_token}).status_code == 302


def test_expired_token_is_rejected(web, monkeypatch):
    _, client, _, tid, _, _, _ = web
    clock = [1_800_000_000]
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: clock[0])
    expired = token(client)
    clock[0] += 3601
    assert client.post(f"/task/{tid}", data={"status": "done", "csrf_token": expired}).status_code == 400


def test_valid_token_does_not_bypass_role_permissions(web):
    _, client, _, _, _, _, _ = web
    with client.session_transaction() as session:
        session.clear()
        session["user"] = "staff@example.test"
    csrf = token(client, "/staff/staff@example.test")
    assert client.post("/tasks/new", data={"csrf_token": csrf, "title": "Denied"}).status_code == 403
    assert client.post("/org/import", data={"csrf_token": csrf, "cancel": "1"}).status_code == 403


def test_import_preview_confirmation_and_cancel_require_tokens(web):
    _, client, conn, _, _, root, _ = web
    csrf = token(client, "/org")
    csv = b"name,email,role\nAdmin,admin@example.test,admin\nStaff,staff@example.test,staff\n"
    pending = root / "org_import_pending.json"
    assert client.post("/org/import", data={"file": (BytesIO(csv), "staff.csv")}).status_code == 400
    assert not pending.exists()
    assert client.post("/org/import", data={"file": (BytesIO(csv), "staff.csv"),
                                            "csrf_token": csrf}).status_code == 302
    assert pending.exists()
    for choice in ("confirm", "cancel"):
        assert client.post("/org/import", data={choice: "1"}).status_code == 400
        assert pending.exists()
    assert client.post("/org/import", data={"confirm": "1", "csrf_token": csrf}).status_code == 302
    assert not pending.exists()
    assert conn.execute("SELECT name FROM staff WHERE email='admin@example.test'").fetchone()[0] == "Admin"
    assert client.post("/org/import", data={"file": (BytesIO(csv), "staff.csv"),
                                            "csrf_token": csrf}).status_code == 302
    assert client.post("/org/import", data={"cancel": "1", "csrf_token": csrf}).status_code == 302
    assert not pending.exists()


def test_all_rendered_post_forms_include_exactly_one_token(web):
    _, client, conn, tid, _, _, _ = web
    with conn:
        conn.execute("UPDATE tasks SET staff_email='manager@example.test', needs_delegation=1, "
                     "suggested_email='staff@example.test' WHERE id=?", (tid,))
        conn.execute("INSERT INTO task_members(task_id,staff_email) VALUES (?,?)", (tid, "staff@example.test"))
    for page in ("/login", "/org", "/tasks/new", f"/task/{tid}", "/staff/manager@example.test", "/dashboard"):
        response = client.get(page)
        assert response.status_code == 200
        forms = [form for form in Forms(response).forms if form["method"] == "post"]
        assert forms
        for form in forms:
            fields = [field for field in form["inputs"] if field.get("name") == "csrf_token"]
            assert len(fields) == 1 and fields[0].get("value"), page


def test_allocation_confirmation_has_one_fresh_token_per_form(web):
    _, client, conn, tid, _, _, _ = web
    with conn:
        conn.execute("INSERT INTO tasks(staff_email,title,estimated_hours,created_at,due_date) VALUES (?,?,?,?,?)",
                     ("manager@example.test", "Overload", 1000000, db.now(), "2099-01-01"))
    csrf = token(client, f"/task/{tid}")
    response = client.post(f"/task/{tid}/delegate", data={"staff_email": "manager@example.test", "csrf_token": csrf})
    assert response.status_code == 200 and b"Workload clash" in response.data
    forms = [form for form in Forms(response).forms if form["method"] == "post"]
    for form in forms:
        fields = [field for field in form["inputs"] if field.get("name") == "csrf_token"]
        assert len(fields) == 1 and fields[0]["value"]
