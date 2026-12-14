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
            "unresolved": [],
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


def test_claude_rejects_duplicate_assigned_but_preserves_distinct_tasks(staff):
    client, _ = fake_client(WORKER)
    create = client.beta.messages.create
    def with_duplicates(**kwargs):
        response = create(**kwargs)
        payload = json.loads(response.content[0].text)
        duplicate = dict(payload["tasks"][0])
        distinct = dict(duplicate, title="Replace network router", description="Replace the failing router")
        payload["tasks"] += [duplicate, distinct]
        response.content[0].text = json.dumps(payload)
        return response
    client.beta.messages.create = with_duplicates
    result = ClaudeClassifier(Directory(staff), client=client).classify(make_mail())
    assert len(result.tasks) == 2
    assert result.tasks[0].title == "Repair network"
    assert result.tasks[1].title == "Replace network router"


@pytest.mark.parametrize("invalid_first", [True, False], ids=["invalid-first", "valid-first"])
def test_invalid_assignment_duplicate_cannot_suppress_valid_assignment(staff, invalid_first):
    client, _ = fake_client(WORKER)
    create = client.beta.messages.create
    def duplicate_with_invalid(**kwargs):
        response = create(**kwargs)
        payload = json.loads(response.content[0].text)
        valid = dict(payload["tasks"][0])
        invalid = dict(valid, assignee_email=UNKNOWN)
        payload["tasks"] = [invalid, valid] if invalid_first else [valid, invalid]
        response.content[0].text = json.dumps(payload)
        return response
    client.beta.messages.create = duplicate_with_invalid
    result = ClaudeClassifier(Directory(staff), client=client).classify(make_mail())
    assert len(result.tasks) == 1
    assert result.tasks[0].assignee == WORKER
    assert result.unresolved == []


def test_conflicting_valid_duplicate_ownership_fails_closed(staff, monkeypatch):
    client, _ = fake_client(WORKER)
    create = client.beta.messages.create
    def conflicting(**kwargs):
        response = create(**kwargs)
        payload = json.loads(response.content[0].text)
        first = dict(payload["tasks"][0])
        second = dict(first, assignee_email=MANAGER)
        payload["tasks"] = [first, second]
        response.content[0].text = json.dumps(payload)
        return response
    client.beta.messages.create = conflicting
    directory = Directory(staff)
    assignments = iter((directory.by_email[WORKER], directory.by_email[MANAGER]))
    monkeypatch.setattr(directory, "best_match", lambda *args, **kwargs: next(assignments))
    with pytest.raises(AIClassificationError) as error:
        ClaudeClassifier(directory, client=client).classify(make_mail())
    assert error.value.code == "AI_INVALID_RESPONSE"


def test_claude_deduplicates_assigned_and_unresolved_same_instruction(staff):
    client, _ = fake_client(WORKER)
    create = client.beta.messages.create
    def mixed_duplicate(**kwargs):
        response = create(**kwargs)
        payload = json.loads(response.content[0].text)
        payload["unresolved"] = [{"title": "Repair network", "description": "Repair the network",
            "priority": "normal", "due_date": "", "due_reason": "",
            "reason": "No unique owner."}]
        response.content[0].text = json.dumps(payload)
        return response
    client.beta.messages.create = mixed_duplicate
    result = ClaudeClassifier(Directory(staff), client=client).classify(make_mail())
    assert len(result.tasks) == 1
    assert result.unresolved == []


def test_missing_unresolved_field_is_rejected(staff):
    client, _ = fake_client(WORKER)
    create = client.beta.messages.create
    def missing(**kwargs):
        response = create(**kwargs)
        payload = json.loads(response.content[0].text)
        payload.pop("unresolved")
        response.content[0].text = json.dumps(payload)
        return response
    client.beta.messages.create = missing
    with pytest.raises(AIClassificationError) as error:
        ClaudeClassifier(Directory(staff), client=client).classify(make_mail())
    assert error.value.code == "AI_INVALID_RESPONSE"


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


@pytest.mark.parametrize("assignee", [INACTIVE, EMPTY, UNKNOWN])
def test_claude_retains_ineligible_assignment_as_unresolved(staff, assignee):
    client, calls = fake_client(assignee)

    classifier = ClaudeClassifier(
        Directory(staff), client=client
    )

    result = classifier.classify(make_mail())
    assert result.actionable is True
    assert result.tasks == []
    assert len(result.unresolved) == 1
    assert result.unresolved[0].assignee is None
    assert result.unresolved[0].title == "Repair network"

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


def test_invalid_assignment_is_retained_for_admin_review(pipeline, monkeypatch):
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

    assert pipeline.ingest(mail) == []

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
    assert stored["error"] is None
    assert stored["recovery_state"] == "REVIEW_REQUIRED"
    assert stored["next_retry_at"] is None
    email_id = pipeline.conn.execute("SELECT id FROM emails WHERE message_id=?", (mail.message_id,)).fetchone()[0]
    review = pipeline.conn.execute("SELECT title,status FROM admin_task_reviews WHERE email_id=?",
                                   (email_id,)).fetchone()
    assert tuple(review) == ("Repair network", "PENDING")
    with pytest.raises(ProcessingDeferredError) as deferred:
        pipeline.ingest(mail)
    assert deferred.value.reason == "MANUAL_REVIEW_REQUIRED"
