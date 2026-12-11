import json
from datetime import date, datetime, timezone
from email.message import EmailMessage
from types import SimpleNamespace

import pytest

from mailtracker import db
from mailtracker.classifier import (
    AIClassificationError,
    Classification,
    ClaudeClassifier,
    Directory,
    TaskDraft,
    eligible_for_automatic_assignment,
)
from mailtracker.config import Staff, load_config
from mailtracker.mailparse import parse_message
from mailtracker.pipeline import Pipeline
from mailtracker.pipeline import ProcessingDeferredError
from mailtracker import pipeline as pipeline_module
from mailtracker import processing_reservations, recovery_policy


MANAGER = "manager@example.test"
WORKER = "worker@example.test"
OTHER = "other@example.test"
INACTIVE = "inactive@example.test"
EMPTY = "empty@example.test"
UNKNOWN = "unknown@example.test"
TODAY = date(2026, 11, 26)


@pytest.fixture
def staff():
    return [
        Staff(
            "Manager", MANAGER,
            role="manager",
            job_description="Supervises IT support and allocates work.",
        ),
        Staff(
            "IT Worker", WORKER,
            manager=MANAGER,
            job_description="Maintains networks and computers.",
            functions=["network", "computer"],
        ),
        Staff(
            "Finance Worker", OTHER,
            manager=MANAGER,
            job_description="Processes invoices and payroll.",
            functions=["invoice", "payroll"],
        ),
        Staff(
            "Inactive Worker", INACTIVE,
            active=False,
            manager=MANAGER,
            job_description="Maintains networks.",
        ),
        Staff(
            "Undocumented Worker", EMPTY,
            manager=MANAGER,
        ),
    ]


def make_mail():
    message = EmailMessage()
    message["From"] = "client@external.test"
    message["To"] = WORKER
    message["Subject"] = "Network repair"
    message["Date"] = "Thu, 26 Nov 2026 09:00:00 +0200"
    message["Message-ID"] = "<assignment-test@example.test>"
    message.set_content("Please repair the network.")
    return parse_message(bytes(message))


def fake_client(assignee):
    calls = []

    def create(**kwargs):
        calls.append(kwargs)

        payload = {
            "actionable": True,
            "summary": "Network repair requested",
            "completes_thread_tasks": False,
            "tasks": [{
                "title": "Repair network",
                "description": "Repair the network",
                "assignee_email": assignee,
                "priority": "normal",
                "due_date": "",
                "due_reason": "",
                "estimated_hours": 2,
                "category": "IT",
            }],
        }

        return SimpleNamespace(
            stop_reason="end_turn",
            content=[
                SimpleNamespace(
                    type="text",
                    text=json.dumps(payload),
                )
            ],
        )

    client = SimpleNamespace(
        beta=SimpleNamespace(
            messages=SimpleNamespace(create=create)
        )
    )

    return client, calls


@pytest.mark.parametrize(
    "active, description, functions, role, expected",
    [
        (True, "IT support", ["network"], "staff", True),
        (True, "IT support", [], "staff", True),
        (True, "", ["network"], "staff", True),
        (True, "", [], "staff", False),
        (False, "IT support", ["network"], "staff", False),
        (True, "", [], "admin", False),
        (True, "   ", ["   "], "staff", False),
    ],
)
def test_employee_eligibility(
    active, description, functions, role, expected
):
    person = Staff(
        "Test Employee",
        "test@example.test",
        active=active,
        job_description=description,
        functions=functions,
        role=role,
    )

    assert eligible_for_automatic_assignment(person) is expected


def test_claude_directory_and_schema_restrictions(staff):
    client, calls = fake_client(WORKER)

    classifier = ClaudeClassifier(
        Directory(staff), client=client
    )

    result = classifier.classify(make_mail())

    assert result.actionable
    assert result.tasks[0].assignee == WORKER

    assert set(classifier.eligible_staff) == {
        MANAGER, WORKER, OTHER
    }

    system = calls[0]["system"][0]["text"]

    assert WORKER in system
    assert INACTIVE not in system
    assert EMPTY not in system

    schema = calls[0]["output_config"]["format"]["schema"]

    allowed = (
        schema["properties"]["tasks"]["items"]
        ["properties"]["assignee_email"]["enum"]
    )

    assert set(allowed) == {MANAGER, WORKER, OTHER}


@pytest.mark.parametrize(
    "assignee",
    [INACTIVE, EMPTY, UNKNOWN],
)
def test_claude_rejects_ineligible_assignee(staff, assignee):
    client, calls = fake_client(assignee)

    classifier = ClaudeClassifier(
        Directory(staff), client=client
    )

    with pytest.raises(ValueError, match="ineligible"):
        classifier.classify(make_mail())

    assert len(calls) == 1


def test_empty_eligible_directory():
    client, calls = fake_client(UNKNOWN)
    directory = Directory([])
    conn = db.connect(":memory:")
    pipeline = Pipeline(
        conn,
        load_config("config.example.yaml"),
        directory,
        ClaudeClassifier(directory, client=client),
    )
    try:
        with pytest.raises(AIClassificationError) as error:
            pipeline.ingest(make_mail())

        assert error.value.code == "AI_NO_ELIGIBLE_STAFF"
        assert calls == []
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        stored = conn.execute("SELECT recovery_state,error_code FROM emails").fetchone()
        assert stored["recovery_state"] == "BLOCKED"
        assert stored["error_code"] == "AI_NO_ELIGIBLE_STAFF"
    finally:
        conn.close()


@pytest.fixture
def pipeline(staff):
    conn = db.connect(":memory:")

    db.sync_staff(conn, staff)

    cfg = load_config("config.example.yaml")
    cfg["routing"]["mode"] = "direct"

    client, _ = fake_client(WORKER)

    directory = Directory(staff)

    tracker = Pipeline(
        conn,
        cfg,
        directory,
        ClaudeClassifier(directory, client=client),
    )

    try:
        yield tracker
    finally:
        conn.close()


def test_available_employee_assigned_directly(pipeline):
    owner, suggested, note = pipeline.route(
        WORKER, hours=2, due=TODAY, today=TODAY
    )

    assert owner == WORKER
    assert suggested is None


def test_overloaded_employee_routes_to_manager(pipeline):
    owner, suggested, note = pipeline.route(
        WORKER, hours=10, due=TODAY, today=TODAY
    )

    assert owner == MANAGER
    assert suggested == WORKER
    assert suggested != OTHER
    assert "No alternative employee" in note


def test_manager_mode_does_not_suggest_inactive_teammate(pipeline):
    pipeline.routing_mode = "manager"
    pipeline.dir.by_email[OTHER].active = False
    with pipeline.conn:
        pipeline.conn.execute(
            "UPDATE staff SET active=0 WHERE email=?",
            (OTHER,),
        )

    owner, suggested, note = pipeline.route(
        WORKER, hours=10, due=TODAY, today=TODAY
    )

    assert owner == MANAGER
    assert suggested == WORKER
    assert "No alternative employee" in note


def test_employee_on_leave_routes_to_manager(pipeline):
    with pipeline.conn:
        pipeline.conn.execute(
            "INSERT INTO leave "
            "(staff_email, start_date, end_date, reason, source) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                WORKER,
                TODAY.isoformat(),
                TODAY.isoformat(),
                "Synthetic test leave",
                "manual",
            ),
        )

    owner, suggested, note = pipeline.route(
        WORKER, hours=2, due=TODAY, today=TODAY
    )

    assert owner == MANAGER
    assert suggested == WORKER
    assert "on leave" in note
    assert "No alternative employee" in note


def test_inactive_manager_rejected(pipeline):
    pipeline.dir.by_email[MANAGER].active = False

    with pytest.raises(ValueError):
        pipeline.route(
            WORKER, hours=10, due=TODAY, today=TODAY
        )


def test_database_inactive_employee_rejected(pipeline):
    with pipeline.conn:
        pipeline.conn.execute(
            "UPDATE staff SET active=0 WHERE email=?",
            (WORKER,),
        )

    with pytest.raises(ValueError):
        pipeline.route(
            WORKER, hours=2, due=TODAY, today=TODAY
        )


def test_invalid_assignment_retained_for_retry(pipeline, monkeypatch):
    class RetryClock:
        current = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)

        def now(self):
            return self.current

    clock = RetryClock()
    monkeypatch.setattr(pipeline_module, "utc_now", clock.now)
    monkeypatch.setattr(recovery_policy, "utc_now", clock.now)
    monkeypatch.setattr(processing_reservations, "utc_now", clock.now)

    class InvalidClassifier:
        def classify(self, mail):
            return Classification(
                True,
                "Invalid synthetic assignment",
                [
                    TaskDraft(
                        title="Repair network",
                        assignee=UNKNOWN,
                    )
                ],
                False,
                engine="test",
            )

    pipeline.classifier = InvalidClassifier()

    mail = make_mail()

    with pytest.raises(ValueError):
        pipeline.ingest(mail)

    count = pipeline.conn.execute(
        "SELECT COUNT(*) FROM tasks"
    ).fetchone()[0]

    assert count == 0

    stored = pipeline.conn.execute(
        "SELECT processed_at, error, recovery_state, error_code, next_retry_at FROM emails "
        "WHERE message_id=?",
        (mail.message_id,),
    ).fetchone()

    assert stored is not None
    assert stored["processed_at"] is None
    assert stored["error"]
    retry_at = stored["next_retry_at"]
    assert stored["recovery_state"] == "RETRY_WAIT"
    assert retry_at is not None

    with pytest.raises(ProcessingDeferredError) as deferred:
        pipeline.ingest(mail)
    assert deferred.value.reason == "RETRY_NOT_DUE"
    assert deferred.value.next_retry_at == retry_at

    client, _ = fake_client(WORKER)

    pipeline.classifier = ClaudeClassifier(
        pipeline.dir, client=client
    )

    clock.current = datetime.fromisoformat(retry_at).astimezone(timezone.utc)
    created = pipeline.ingest(mail)

    assert len(created) == 1

    stored = pipeline.conn.execute(
        "SELECT processed_at, error FROM emails "
        "WHERE message_id=?",
        (mail.message_id,),
    ).fetchone()

    assert stored["processed_at"] is not None
    assert stored["error"] is None
    assert pipeline.ingest(mail) == []
