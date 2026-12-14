from datetime import date, datetime
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest

from mailtracker import db
from mailtracker.classifier import AIClassificationError, ClaudeClassifier, Directory, FallbackClassifier, RuleClassifier
from mailtracker.config import Staff, load_config, load_staff
from mailtracker.mailparse import parse_message
from mailtracker.pipeline import Pipeline
from mailtracker.scheduling import Calendar, allocate, extract_deadline

ROOT = Path(__file__).resolve().parent.parent
FRI = datetime(2026, 11, 6, 9, 0)  # a Friday
CAL = Calendar(workday_hours=7)


def test_sync_staff_repeatedly_preserves_inactive_status_and_manager_link():
    conn = db.connect(":memory:")
    staff = [
        Staff("Manager", "manager@example.test", role="manager", active=False),
        Staff("Report", "report@example.test", manager="manager@example.test", active=True),
    ]
    db.sync_staff(conn, staff)
    db.sync_staff(conn, staff)
    rows = {r["email"]: r for r in conn.execute("SELECT email, active, manager FROM staff")}
    assert rows["manager@example.test"]["active"] == 0
    assert rows["report@example.test"]["manager"] == "manager@example.test"
    assert rows["report@example.test"]["active"] == 1


def test_graph_mailbox_selection_omits_inactive_staff():
    from mailtracker.sources import build_source

    conn = db.connect(":memory:")
    db.sync_staff(conn, [Staff("Active", "active@example.test"),
                         Staff("Inactive", "held@gmail.com", active=False)])
    source = build_source({"mail_source": "graph_mailboxes", "graph": {"domains": [], "extra_mailboxes": []}}, conn)
    assert source.mailboxes == ["active@example.test"]


@pytest.mark.parametrize("command", ["init", "serve"])
def test_init_and_serve_setup_keep_configured_inactive_staff(tmp_path, command):
    import yaml
    from types import SimpleNamespace
    from mailtracker.__main__ import _setup

    staff_path = tmp_path / "staff.yaml"
    staff_path.write_text(yaml.safe_dump({"staff": [
        {"name": "CEO", "email": "ceo@example.test", "role": "admin", "active": True},
        {"name": "Manager", "email": "manager@gmail.com", "role": "manager",
         "manager": "ceo@example.test", "active": False},
        {"name": "Report", "email": "report@example.test", "role": "staff",
         "manager": "manager@gmail.com", "active": True},
    ]}), encoding="utf-8")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"environment": "development", "database": str(tmp_path / "db.sqlite"),
                                           "dashboard": {"host": "127.0.0.1"}}), encoding="utf-8")
    args = SimpleNamespace(config=str(config_path), staff=str(staff_path), cmd=command, db=None,
                           development=True)
    cfg, conn, _ = _setup(args)
    rows = {r["email"]: r for r in conn.execute("SELECT email, active, manager FROM staff")}
    assert rows["manager@gmail.com"]["active"] == 0
    assert rows["report@example.test"]["manager"] == "manager@gmail.com"
    conn.close()


@pytest.fixture
def staff():
    return load_staff(ROOT / "staff.example.yaml")


@pytest.fixture
def directory(staff):
    return Directory(staff)


def make(frm, to, subject, body, cc="", headers=None, date_="Fri, 06 Nov 2026 09:00:00 +0200", **kw):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Date"] = frm, to, subject, date_
    if cc:
        m["Cc"] = cc
    for k, v in (headers or {}).items():
        m[k] = v
    m.set_content(body)
    return bytes(m)


# ---------------------------------------------------------------- deadlines

@pytest.mark.parametrize("text,expected", [
    ("please send it by 20 November", date(2026, 11, 20)),
    ("deadline is 2026-12-01", date(2026, 12, 1)),
    ("need it by 15/11/2026", date(2026, 11, 15)),
    ("can you do this tomorrow", date(2026, 11, 9)),        # Saturday -> Monday
    ("urgent, asap please", date(2026, 11, 6)),
    ("by Wednesday please", date(2026, 11, 11)),
    ("by next Tuesday", date(2026, 11, 10)),
    ("before end of month", date(2026, 11, 30)),
    ("within 3 working days", date(2026, 11, 11)),
    ("within two weeks", date(2026, 11, 20)),
    ("by 3 March", date(2027, 3, 3)),
])
def test_extract_deadline(text, expected):
    assert extract_deadline(text, FRI, CAL)[0] == expected


def test_no_deadline():
    assert extract_deadline("hello, here is some information", FRI, CAL) == (None, "")


def test_allocate_default_turnaround_and_backlog():
    turn = {"urgent": 1, "high": 2, "normal": 5, "low": 10}
    a = allocate(received=FRI, priority="normal", estimated_hours=2, explicit_due=None, due_reason="",
                 open_load_hours=0, cal=CAL, turnaround=turn)
    assert a.due_date == date(2026, 11, 13) and a.due_source == "default" and not a.at_risk
    # 70h backlog pushes a normal task out to fit
    b = allocate(received=FRI, priority="normal", estimated_hours=7, explicit_due=None, due_reason="",
                 open_load_hours=70, cal=CAL, turnaround=turn)
    assert b.due_date == CAL.add_workdays(FRI.date(), 11)


def test_allocate_explicit_due_flags_risk():
    a = allocate(received=FRI, priority="high", estimated_hours=10, explicit_due=date(2026, 11, 9),
                 due_reason="by monday", open_load_hours=6, cal=CAL, turnaround={})
    assert a.due_date == date(2026, 11, 9) and a.at_risk and a.planned_start == date(2026, 11, 6)


# ---------------------------------------------------------------- parsing / routing

def test_parse_catchall_headers_and_reply_stripping():
    raw = make("Bob <bob@x.com>", "anyone@avemel.com", "Re: Hi", "Please call me.\n\nOn Mon, Bob wrote:\n> old",
               headers={"Delivered-To": "accounts@avemel.com", "References": "<root@x>"})
    p = parse_message(raw)
    assert "accounts@avemel.com" in p.all_recipients
    assert p.thread_id == "<root@x>"
    assert "old" not in p.body


def test_alias_routes_to_owner(directory):
    p = parse_message(make("c@client.com", "accounts@avemel.com", "Invoice", "Please send the invoice."))
    r = RuleClassifier(directory).classify(p)
    assert r.actionable and r.tasks[0].assignee == "sipho@avemel.com"


def test_unknown_address_routes_by_job_function(directory):
    p = parse_message(make("c@client.com", "hello@avemel.com", "Printer broken",
                           "Can you fix the printer and reset my password?"))
    r = RuleClassifier(directory).classify(p)
    assert r.tasks[0].assignee == "johan@avemel.com"


def test_newsletters_and_outgoing_ignored(directory):
    news = parse_message(make("news@shop.com", "info@avemel.com", "Sale", "Please buy",
                              headers={"List-Unsubscribe": "<mailto:x>"}))
    out = parse_message(make("priya@avemel.com", "client@x.com", "Proposal", "Please find our proposal."))
    clf = RuleClassifier(directory)
    assert not clf.classify(news).actionable
    assert not clf.classify(out).actionable


# ---------------------------------------------------------------- pipeline

@pytest.fixture
def pipeline(staff, directory):
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["routing"]["mode"] = "direct"
    conn = db.connect(":memory:")
    db.sync_staff(conn, staff)
    return Pipeline(conn, cfg, directory, RuleClassifier(directory))


def test_pipeline_creates_task_with_email_deadline_and_dedupes(pipeline):
    raw = make("thandi@avemel.com", "sipho@avemel.com", "VAT", "Please submit the VAT return by 20 November.",
               headers={"Message-ID": "<a1@x>"})
    ids = pipeline.ingest_raw(raw)
    assert len(ids) == 1
    t = pipeline.conn.execute("SELECT * FROM tasks WHERE id=?", (ids[0],)).fetchone()
    assert t["staff_email"] == "sipho@avemel.com" and t["due_date"] == "2026-11-20" and t["due_source"] == "email"
    assert pipeline.ingest_raw(raw) == []


def test_reply_marks_thread_done(pipeline):
    pipeline.ingest_raw(make("c@client.com", "it@avemel.com", "VPN", "Can you set up VPN access?",
                             headers={"Message-ID": "<root@c>"}))
    pipeline.ingest_raw(make("johan@avemel.com", "c@client.com", "Re: VPN", "All done, VPN is set up.",
                             headers={"Message-ID": "<r1@c>", "In-Reply-To": "<root@c>", "References": "<root@c>"}))
    row = pipeline.conn.execute("SELECT status FROM tasks").fetchone()
    assert row["status"] == "done"


# ---------------------------------------------------------------- Claude engine (mocked client)

class FakeMessages:
    def __init__(self, text, stop="end_turn"):
        self.text, self.stop, self.calls = text, stop, []

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(stop_reason=self.stop, content=[SimpleNamespace(type="text", text=self.text)])


def fake_client(text, stop="end_turn"):
    msgs = FakeMessages(text, stop)
    return SimpleNamespace(beta=SimpleNamespace(messages=msgs)), msgs


def test_claude_classifier_maps_output(directory):
    client, msgs = fake_client('{"actionable": true, "summary": "quote", "completes_thread_tasks": false, "unresolved": [], "tasks": ['
                               '{"title": "Send quote", "description": "d", "assignee_email": "priya@avemel.com", '
                               '"priority": "high", "due_date": "2026-11-12", "due_reason": "by Thursday", '
                               '"estimated_hours": 3, "category": "sales"}]}')
    clf = ClaudeClassifier(directory, client=client)
    r = clf.classify(parse_message(make("a@b.com", "sales@avemel.com", "Quote", "Quote by Thursday please")))
    assert r.engine == "claude" and r.tasks[0].due_date == date(2026, 11, 12) and r.tasks[0].estimated_hours == 3
    call = msgs.calls[0]
    assert call["model"] == "claude-opus-5-5" and call["output_config"]["format"]["type"] == "json_schema"
    assert "Accounts Example" in call["system"][0]["text"]


def test_classifier_refusal_fails_closed(directory):
    client, _ = fake_client("", stop="refusal")
    clf = FallbackClassifier(ClaudeClassifier(directory, client=client), RuleClassifier(directory))
    with pytest.raises(AIClassificationError) as exc_info:
        clf.classify(parse_message(make("a@b.com", "sales@avemel.com", "Quote", "Please send a quote")))
    assert exc_info.value.code == "AI_REFUSAL"
