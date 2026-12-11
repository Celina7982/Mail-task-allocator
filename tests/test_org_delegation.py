import sqlite3
from contextlib import closing
import hashlib
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

from mailtracker import db, restore
from mailtracker.capacity import availability
from mailtracker.classifier import Directory, RuleClassifier
from mailtracker.config import load_config, load_staff
from mailtracker.mailparse import parse_message
from mailtracker.org import OrgImportError, build_staff, read_rows, subordinates, write_staff_yaml
from mailtracker.pipeline import Pipeline, add_member, delegate
from mailtracker.schema_identity import SchemaIdentityKind, inspect_schema_identity

from test_tracker import make

ROOT = Path(__file__).resolve().parent.parent
ORG = ROOT / "organogram.example.csv"
LEGACY_CORE = ROOT / "audit-backups" / "610C-4D-4B-1" / "db.py.pre-schema-foundations.bak"


def active_org_staff():
    rows = read_rows(ORG)
    for row in rows:
        row["active"] = "true"
    return build_staff(rows)[0]


# ---------------------------------------------------------------- organogram import

def test_import_preserves_inactive_manager_and_requires_explicit_reactivation():
    from mailtracker.config import Staff

    existing = [Staff("Manager", "manager@example.test", role="manager", active=False)]
    rows = [
        {"name": "Manager", "email": "manager@example.test", "role": "manager"},
        {"name": "Report", "email": "report@example.test", "manager": "manager@example.test"},
    ]
    imported, _ = build_staff(rows, existing)
    by_email = {person.email: person for person in imported}
    assert by_email["manager@example.test"].active is False
    assert by_email["report@example.test"].active is False
    assert by_email["report@example.test"].manager == "manager@example.test"

    rows[0]["active"] = "true"
    reactivated, _ = build_staff(rows, existing)
    assert {person.email: person for person in reactivated}["manager@example.test"].active is True


def test_new_organogram_records_are_inactive_without_explicit_active_value():
    imported, _ = build_staff([{"name": "New", "email": "new@example.test"}])
    assert imported[0].active is False


def test_import_builds_teams_and_roles():
    staff, notes = build_staff(read_rows(ORG))
    by = {s.email: s for s in staff}
    assert by["lindiwe@avemel.com"].manager == "kabelo@avemel.com"
    assert by["sipho@avemel.com"].manager == "naledi@avemel.com"      # given by full name in the CSV
    assert by["kabelo@avemel.com"].role == "manager"                  # has a direct report
    assert by["lindiwe@avemel.com"].role == "staff"
    assert by["ceo@avemel.com"].role == "admin"
    assert by["priya@avemel.com"].aliases == ["sales@avemel.com", "info@avemel.com"]
    assert set(subordinates([{"email": s.email, "manager": s.manager} for s in staff], "thandi@avemel.com")) == \
        {"kabelo@avemel.com", "lindiwe@avemel.com", "johan@avemel.com"}


def test_import_headings_are_flexible_and_root_does_not_become_admin_implicitly():
    data = ("Employee Name;E-mail;Position;Line Manager\n"
            "Boss;boss@x.com;MD;\nWorker;w@x.com;Clerk;boss@x.com\n").encode()
    staff, notes = build_staff(read_rows(data=data, filename="o.csv"))
    assert [s.role for s in staff] == ["manager", "staff"]


def test_import_keeps_only_explicitly_assigned_admin():
    rows = [{"name": "CEO", "email": "ceo@example.test", "role": "admin"},
            {"name": "Worker", "email": "worker@example.test", "manager": "ceo@example.test"}]
    staff, _ = build_staff(rows)
    assert [(s.email, s.role) for s in staff] == [("ceo@example.test", "admin"),
                                                  ("worker@example.test", "staff")]


def test_import_keeps_existing_details_and_flags_leavers(tmp_path):
    existing = load_staff(ROOT / "staff.example.yaml")
    rows = [{"name": "Executive Example", "email": "ceo@avemel.com", "role": "admin"},
            {"name": "Accounts Example", "email": "sipho@avemel.com", "manager": "ceo@avemel.com"}]
    staff, notes = build_staff(rows, existing)
    sipho = next(s for s in staff if s.email == "sipho@avemel.com")
    assert "accounts@avemel.com" in sipho.aliases and "invoice" in sipho.functions
    assert any("deactivated" in n for n in notes)
    out = tmp_path / "staff.yaml"
    out.write_text("old")
    backup = write_staff_yaml(staff, out)
    assert backup.read_text() == "old" and [s.email for s in load_staff(out)] == ["ceo@avemel.com", "sipho@avemel.com"]


def test_people_without_email_are_skipped_and_reports_lifted():
    data = ("name,email,reports to\nBoss,boss@x.com,\nSupervisor,,Boss\nWorker,w@x.com,Supervisor\n"
            "Cleaner,,Supervisor\n").encode()
    staff, notes = build_staff(read_rows(data=data, filename="o.csv"))
    assert [(s.email, s.manager) for s in staff] == [("boss@x.com", ""), ("w@x.com", "boss@x.com")]
    assert any("without a work email" in n and "Cleaner" in n for n in notes)


@pytest.mark.parametrize("csv_text,error", [
    ("name,email,manager\nA,a@x.com,Nobody\n", "not in the organogram"),
    ("name,email,manager\nA,a@x.com,b@x.com\nB,b@x.com,a@x.com\n", "reporting loop"),
    ("name,email\nA,a@x.com\nB,a@x.com\n", "duplicate"),
    ("name,title\nA,x\n", "missing column"),
])
def test_import_rejects_bad_files(csv_text, error):
    with pytest.raises(OrgImportError, match=error):
        build_staff(read_rows(data=csv_text.encode(), filename="o.csv"))


def test_excel_import(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    wb.active.append(["Name", "Email", "Reports to"])
    wb.active.append(["Boss", "boss@x.com", None])
    wb.active.append(["Worker", "w@x.com", "Boss"])
    path = tmp_path / "org.xlsx"
    wb.save(path)
    staff, _ = build_staff(read_rows(path))
    assert staff[1].manager == "boss@x.com"


# ---------------------------------------------------------------- routing via manager and delegation

@pytest.fixture
def org_pipeline():
    staff = active_org_staff()
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["routing"]["mode"] = "manager"
    conn = db.connect(":memory:")
    db.sync_staff(conn, staff)
    d = Directory(staff)
    return Pipeline(conn, cfg, d, RuleClassifier(d))


def task(p, tid):
    return p.conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()


def test_manager_mode_routes_client_mail_to_manager(org_pipeline):
    [tid] = org_pipeline.ingest_raw(make("c@client.com", "accounts@avemel.com", "Invoice", "Please resend the invoice."))
    t = task(org_pipeline, tid)
    assert t["staff_email"] == "naledi@avemel.com" and t["suggested_email"] == "sipho@avemel.com"
    assert t["needs_delegation"] == 1


def test_manager_in_chain_assigning_directly_skips_delegation(org_pipeline):
    [tid] = org_pipeline.ingest_raw(make("thandi@avemel.com", "lindiwe@avemel.com", "Order", "Please order the tiles."))
    t = task(org_pipeline, tid)
    assert t["staff_email"] == "lindiwe@avemel.com" and t["needs_delegation"] == 0


def test_direct_mode_unchanged(org_pipeline):
    org_pipeline.routing_mode = "direct"
    [tid] = org_pipeline.ingest_raw(make("c@client.com", "accounts@avemel.com", "Invoice", "Please resend the invoice."))
    assert task(org_pipeline, tid)["staff_email"] == "sipho@avemel.com"


def test_delegate_keeps_manager_as_member_and_members_can_close(org_pipeline):
    p = org_pipeline
    [tid] = p.ingest_raw(make("c@client.com", "thandi@avemel.com", "Snags", "Please clear the snag list on site.",
                              headers={"Message-ID": "<s1@c>"}))
    with p.conn:
        delegate(p.conn, tid, "kabelo@avemel.com", "thandi@avemel.com", keep_as_member=True)
        add_member(p.conn, tid, "lindiwe@avemel.com", "kabelo@avemel.com")
    members = {r[0] for r in p.conn.execute("SELECT staff_email FROM task_members WHERE task_id=?", (tid,))}
    assert task(p, tid)["staff_email"] == "kabelo@avemel.com" and members == {"thandi@avemel.com", "lindiwe@avemel.com"}
    p.ingest_raw(make("lindiwe@avemel.com", "c@client.com", "Re: Snags", "All done, snag list cleared.",
                      headers={"Message-ID": "<s2@c>", "In-Reply-To": "<s1@c>", "References": "<s1@c>"}))
    assert task(p, tid)["status"] == "done"


def test_suggested_person_finishing_gets_credit(org_pipeline):
    p = org_pipeline
    [tid] = p.ingest_raw(make("c@client.com", "it@avemel.com", "VPN", "Can you set up VPN access?",
                              headers={"Message-ID": "<v1@c>"}))
    assert task(p, tid)["staff_email"] == "thandi@avemel.com"
    p.ingest_raw(make("johan@avemel.com", "c@client.com", "Re: VPN", "Done, VPN is set up.",
                      headers={"Message-ID": "<v2@c>", "In-Reply-To": "<v1@c>", "References": "<v1@c>"}))
    t = task(p, tid)
    assert t["status"] == "done" and t["staff_email"] == "johan@avemel.com"


def test_old_database_is_upgraded(tmp_path):
    source = tmp_path / "old.db"
    staging = tmp_path / "old-staging.db"
    loader = SourceFileLoader("archived_legacy_core_for_org_test", str(LEGACY_CORE))
    spec = spec_from_loader(loader.name, loader)
    archived = module_from_spec(spec)
    loader.exec_module(archived)

    old = archived.connect(str(source))
    try:
        old.execute(
            "INSERT INTO staff(email,name,role) VALUES(?,?,?)",
            ("migration@example.test", "Migration Fixture", "staff"),
        )
        task_id = old.execute(
            "INSERT INTO tasks(staff_email,title,created_at,due_date) VALUES(?,?,?,?)",
            ("migration@example.test", "Preserved task", "2020-01-01", "2020-01-02"),
        ).lastrowid
        old.execute(
            "INSERT INTO mail_cursors(mailbox,folder,last_seen) VALUES(?,?,?)",
            ("migration@example.test", "inbox", "2019-12-31T00:00:00Z"),
        )
        old.commit()
    finally:
        old.close()

    source_before = hashlib.sha256(source.read_bytes()).hexdigest()
    with closing(sqlite3.connect(source)) as original, closing(
        sqlite3.connect(staging)
    ) as copy:
        original.backup(copy)
        copy.execute("PRAGMA journal_mode=DELETE")
    with closing(sqlite3.connect(staging)) as connection:
        identity = inspect_schema_identity(connection)
        assert identity.kind is SchemaIdentityKind.UNMARKED_LEGACY_CANDIDATE

    with pytest.raises(db.SchemaIdentityError):
        db.connect(str(source))
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_before

    restore._migrate_legacy_staging(staging, identity)
    conn = db.connect(str(staging))
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
        assert {"needs_delegation", "suggested_email", "delegated_by"} <= cols
        assert "department" in {r[1] for r in conn.execute("PRAGMA table_info(staff)")}
        assert [tuple(row) for row in conn.execute("SELECT id,title FROM tasks")] == [
            (task_id, "Preserved task")
        ]
        assert [tuple(row) for row in conn.execute("SELECT last_seen FROM mail_cursors")] == [
            ("2019-12-31T00:00:00Z",)
        ]
    finally:
        conn.close()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_before


# ---------------------------------------------------------------- capacity

def busy(p, email, hours, days=5, *, start_date=None):
    from datetime import date, timedelta
    start_date = start_date if start_date is not None else date.today()
    with p.conn:
        p.conn.execute("INSERT INTO tasks(staff_email, title, status, estimated_hours, created_at, planned_start, "
                       "due_date) VALUES (?,?,?,?,?,?,?)", (email, "Existing work", "open", hours,
                       start_date.isoformat(), start_date.isoformat(),
                       (start_date + timedelta(days=days)).isoformat()))


def test_availability_counts_overlapping_work_and_team_shares(org_pipeline):
    from datetime import date, timedelta
    from mailtracker.capacity import availability
    p = org_pipeline
    due = p.cal.add_workdays(date.today(), 4)
    free_before = availability(p.conn, "sipho@avemel.com", 1, due, p.cal).free
    busy(p, "sipho@avemel.com", 14, days=(due - date.today()).days)
    a = availability(p.conn, "sipho@avemel.com", 1, due, p.cal)
    assert round(free_before - a.free) == 14
    tid = p.conn.execute("SELECT MAX(id) FROM tasks").fetchone()[0]
    with p.conn:
        add_member(p.conn, tid, "thandi@avemel.com", "x")          # work now shared by two people
    assert round(free_before - availability(p.conn, "sipho@avemel.com", 1, due, p.cal).free) == 7
    full = availability(p.conn, "sipho@avemel.com", free_before, due, p.cal)
    assert not full.fits and full.next_fit and full.next_fit > due


def test_manager_mode_suggests_teammate_with_room(org_pipeline):
    p = org_pipeline
    busy(p, "lindiwe@avemel.com", 300, days=10)                   # Lindiwe is full
    # Kabelo is Lindiwe's manager; Lindiwe has no teammates under Kabelo, so add one to the directory.
    [tid] = p.ingest_raw(make("c@client.com", "johan@avemel.com", "Laptop", "Please fix my laptop password."))
    t = task(p, tid)
    assert t["staff_email"] == "thandi@avemel.com" and t["suggested_email"] == "johan@avemel.com"
    assert "free before the due date" in t["allocation_note"]


def test_overloaded_person_is_routed_to_manager_even_in_direct_mode(org_pipeline):
    p = org_pipeline
    p.routing_mode = "direct"
    raw = make("c@client.com", "it@avemel.com", "Printer", "Please fix the printer.")
    received = parse_message(raw).received_at.date()
    busy(p, "johan@avemel.com", 300, days=10, start_date=received)
    due = p.cal.add_workdays(received, p.turnaround["normal"])
    assert not availability(p.conn, "johan@avemel.com", p.default_hours, due, p.cal, today=received).fits, \
        "Fixture must overload Johan within the email's turnaround window"
    [tid] = p.ingest_raw(raw)
    t = task(p, tid)
    assert t["staff_email"] == "thandi@avemel.com" and t["needs_delegation"] == 1
    assert "fully booked" in t["allocation_note"] or "nobody in the team" in t["allocation_note"]


def test_manager_mode_picks_alternative_when_first_choice_is_full(org_pipeline):
    p = org_pipeline
    raw = make("c@client.com", "it@avemel.com", "Printer", "Please fix the printer.")
    received = parse_message(raw).received_at.date()
    busy(p, "johan@avemel.com", 300, days=10, start_date=received)  # Kabelo is Thandi's other report
    due = p.cal.add_workdays(received, p.turnaround["normal"])
    assert not availability(p.conn, "johan@avemel.com", p.default_hours, due, p.cal, today=received).fits, \
        "Fixture must overload Johan within the email's turnaround window"
    [tid] = p.ingest_raw(raw)
    t = task(p, tid)
    assert t["staff_email"] == "thandi@avemel.com"
    # Kabelo has capacity but no documented responsibility for printer repair.
    assert t["suggested_email"] == "johan@avemel.com"
    assert "No alternative employee automatically recommended" in t["allocation_note"]
