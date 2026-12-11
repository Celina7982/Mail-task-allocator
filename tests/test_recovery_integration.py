"""Offline SQLite integration tests for email recovery."""

import inspect
import json
from datetime import datetime, timedelta, timezone

import pytest

from mailtracker import db
from mailtracker import pipeline as pipeline_module
from mailtracker import recovery_policy
from mailtracker import processing_reservations
from mailtracker.classifier import (
    AIClassificationError,
    Classification,
    FallbackClassifier,
)
from mailtracker.circuit_breaker import CircuitBreaker
from mailtracker.mailparse import ParsedEmail
from mailtracker.email_recovery import (
    EmailRecoveryError,
    reconstruct_email,
)


class FakeClassifier:
    name = "synthetic"

    def __init__(self):
        self.failure = None
        self.calls = 0
        self.received = []

    def classify(self, mail, today=None):
        self.calls += 1
        self.received.append(mail)

        if self.failure is not None:
            raise self.failure

        return Classification(
            actionable=False,
            summary="Synthetic classification",
            tasks=[],
            completes_thread_tasks=False,
            engine="synthetic",
        )


@pytest.fixture
def environment():
    conn = db.connect(":memory:")

    # Locate the actual pipeline class without assuming
    # its constructor or creating production configuration.
    candidates = [
        cls for _, cls in inspect.getmembers(
            pipeline_module, inspect.isclass
        )
        if cls.__module__ == pipeline_module.__name__
        and "ingest" in cls.__dict__
        and "ingest_raw" in cls.__dict__
    ]

    assert len(candidates) == 1

    pipeline = candidates[0].__new__(candidates[0])

    classifier = FakeClassifier()

    pipeline.conn = conn
    pipeline.classifier = classifier

    mail = ParsedEmail(
        message_id="<synthetic-recovery@example.test>",
        thread_id="<synthetic-thread@example.test>",
        sender="sender@example.test",
        sender_name="Synthetic Sender",
        to=["worker@example.test"],
        cc=["manager@example.test"],
        delivered_to=["archive@example.test"],
        subject="Synthetic recovery test",
        received_at=datetime(
            2026, 11, 27, 10, 0, 0, 123456,
            tzinfo=timezone.utc,
        ),
        body="Synthetic email content only.",
        is_automated=True,
        attachments=["report.pdf", "summary.xlsx"],
    )

    try:
        yield pipeline, classifier, conn, mail
    finally:
        conn.close()


def stored(conn):
    row = conn.execute(
        "SELECT * FROM emails"
    ).fetchone()

    assert row is not None

    return row


def assert_no_tasks(conn):
    assert conn.execute(
        "SELECT COUNT(*) FROM tasks"
    ).fetchone()[0] == 0

    assert conn.execute(
        "SELECT COUNT(*) FROM task_events"
    ).fetchone()[0] == 0


def assert_retry_delay(row, seconds):
    started = datetime.fromisoformat(
        row["last_attempt_at"]
    )

    scheduled = datetime.fromisoformat(
        row["next_retry_at"]
    )

    assert started.utcoffset() == timedelta(0)
    assert scheduled.utcoffset() == timedelta(0)

    assert scheduled >= (
        started + timedelta(seconds=seconds)
    )


class ControlledClock:
    def __init__(self):
        self.current = datetime(
            2026, 11, 27, 12, 0,
            tzinfo=timezone.utc,
        )
        self.monotonic_value = 1000.0

    def utc_now(self):
        return self.current

    def monotonic(self):
        return self.monotonic_value

    def advance_to(self, timestamp):
        destination = datetime.fromisoformat(
            timestamp
        ).astimezone(timezone.utc)

        assert destination >= self.current

        elapsed = (
            destination - self.current
        ).total_seconds()

        self.current = destination
        self.monotonic_value += elapsed


@pytest.fixture
def recovery_clock(monkeypatch):
    clock = ControlledClock()

    monkeypatch.setattr(
        pipeline_module,
        "utc_now",
        clock.utc_now,
    )

    monkeypatch.setattr(
        recovery_policy,
        "utc_now",
        clock.utc_now,
    )
    monkeypatch.setattr(
        processing_reservations,
        "utc_now",
        clock.utc_now,
    )

    return clock


def assert_processing_deferred(
    pipeline, classifier, conn, mail, reason
):
    before = dict(stored(conn))
    calls_before = classifier.calls

    # Verify both public processing entry points.
    operations = (
        lambda: pipeline.ingest(mail),
        lambda: pipeline.process_stored_email(
            before["id"]
        ),
    )

    for operation in operations:
        with pytest.raises(
            pipeline_module.ProcessingDeferredError
        ) as captured:
            operation()

        assert captured.value.reason == reason

        assert captured.value.next_retry_at == (
            before["next_retry_at"]
        )

        assert classifier.calls == calls_before
        assert dict(stored(conn)) == before

        assert_no_tasks(conn)


def advance_retry(clock, conn):
    row = stored(conn)

    assert row["recovery_state"] == "RETRY_WAIT"
    assert row["next_retry_at"] is not None

    clock.advance_to(row["next_retry_at"])


def test_successful_metadata_round_trip(environment):
    pipeline, classifier, conn, mail = environment

    assert pipeline.ingest(mail) == []

    row = stored(conn)

    assert row["recovery_version"] == 1
    assert row["recovery_state"] == "COMPLETED"
    assert row["processed_at"] is not None
    assert row["last_attempt_at"] is not None
    assert row["error"] is None
    assert row["error_code"] is None
    assert row["next_retry_at"] is None
    assert row["attempt_count"] == 0

    assert json.loads(row["to_json"]) == mail.to
    assert json.loads(row["cc_json"]) == mail.cc

    assert json.loads(
        row["delivered_to_json"]
    ) == mail.delivered_to

    assert json.loads(
        row["attachments_json"]
    ) == mail.attachments

    assert row["is_automated"] == 1

    assert reconstruct_email(row) == mail
    assert classifier.received[0] == mail

    assert_no_tasks(conn)


@pytest.mark.parametrize("code", [
    "AI_INVALID_RESPONSE",
    "AI_UNEXPECTED",
])
def test_individual_failures_are_persisted(
    environment, code, recovery_clock
):
    pipeline, classifier, conn, mail = environment

    classifier.failure = AIClassificationError(code)

    for count in (1, 2, 3):
        if count > 1:
            assert_processing_deferred(
                pipeline, classifier, conn, mail,
                "RETRY_NOT_DUE",
            )

            advance_retry(recovery_clock, conn)

        with pytest.raises(AIClassificationError):
            pipeline.ingest(mail)

        row = stored(conn)

        assert row["attempt_count"] == count
        assert row["processed_at"] is None
        assert row["error_code"] == code
        assert row["last_attempt_at"] is not None

        if count < 3:
            assert row["recovery_state"] == "RETRY_WAIT"

            assert_retry_delay(
                row, 60 if count == 1 else 120
            )
        else:
            assert row["recovery_state"] == "REVIEW_REQUIRED"
            assert row["next_retry_at"] is None

        assert_no_tasks(conn)

    assert classifier.calls == 3

    assert_processing_deferred(
        pipeline, classifier, conn, mail,
        "MANUAL_REVIEW_REQUIRED",
    )


@pytest.mark.parametrize("code", [
    "AI_RATE_LIMIT",
    "AI_TIMEOUT",
    "AI_CONNECTION",
    "AI_OVERLOADED",
    "AI_SERVER_ERROR",
    "AI_CIRCUIT_OPEN",
    "AI_CIRCUIT_BUSY",
])
def test_service_failure_preserves_count(
    environment, code, recovery_clock
):
    pipeline, classifier, conn, mail = environment

    classifier.failure = AIClassificationError(
        "AI_INVALID_RESPONSE"
    )

    with pytest.raises(AIClassificationError):
        pipeline.ingest(mail)

    assert stored(conn)["attempt_count"] == 1

    classifier.failure = AIClassificationError(code)

    assert_processing_deferred(
        pipeline, classifier, conn, mail,
        "RETRY_NOT_DUE",
    )

    advance_retry(recovery_clock, conn)

    with pytest.raises(AIClassificationError):
        pipeline.ingest(mail)

    row = stored(conn)

    assert row["recovery_state"] == "RETRY_WAIT"
    assert row["attempt_count"] == 1
    assert row["error_code"] == code
    assert row["processed_at"] is None

    assert_retry_delay(
        row, 15 if code == "AI_CIRCUIT_BUSY" else 60
    )

    assert_no_tasks(conn)


@pytest.mark.parametrize("code", [
    "AI_MISSING_CREDENTIALS",
    "AI_AUTHENTICATION",
    "AI_PERMISSION",
    "AI_SPEND_LIMIT",
    "AI_ORG_HOLD",
    "AI_CIRCUIT_BLOCKED",
])
def test_blocking_failure_is_persisted(
    environment, code
):
    pipeline, classifier, conn, mail = environment

    classifier.failure = AIClassificationError(code)

    with pytest.raises(AIClassificationError):
        pipeline.ingest(mail)

    row = stored(conn)

    assert row["recovery_state"] == "BLOCKED"
    assert row["attempt_count"] == 0
    assert row["error_code"] == code
    assert row["next_retry_at"] is None
    assert row["processed_at"] is None

    assert_no_tasks(conn)

    assert_processing_deferred(
        pipeline, classifier, conn, mail,
        "RECOVERY_BLOCKED",
    )


@pytest.mark.parametrize("code", [
    "AI_REFUSAL",
    "AI_CONTENT_TOO_LARGE",
    "AI_OUTPUT_LIMIT",
    "AI_BAD_REQUEST",
])
def test_manual_review_is_persisted(
    environment, code
):
    pipeline, classifier, conn, mail = environment

    classifier.failure = AIClassificationError(code)

    with pytest.raises(AIClassificationError):
        pipeline.ingest(mail)

    row = stored(conn)

    assert row["recovery_state"] == "REVIEW_REQUIRED"
    assert row["attempt_count"] == 0
    assert row["next_retry_at"] is None
    assert row["error_code"] == code
    assert row["processed_at"] is None

    assert_no_tasks(conn)

    assert_processing_deferred(
        pipeline, classifier, conn, mail,
        "MANUAL_REVIEW_REQUIRED",
    )


def test_circuit_cooldown_is_persisted(
    environment, recovery_clock
):
    pipeline, classifier, conn, mail = environment

    breaker = CircuitBreaker(
        base_seconds=300,
        max_seconds=900,
        clock=recovery_clock.monotonic,
    )

    classifier.failure = AIClassificationError(
        "AI_RATE_LIMIT"
    )

    pipeline.classifier = FallbackClassifier(
        classifier,
        breaker=breaker,
    )

    with pytest.raises(AIClassificationError):
        pipeline.ingest(mail)

    row = stored(conn)

    assert row["recovery_state"] == "RETRY_WAIT"
    assert row["attempt_count"] == 0

    assert_retry_delay(row, 300)

    before = dict(stored(conn))
    breaker_before = breaker.snapshot()

    assert before["error_code"] == "AI_RATE_LIMIT"
    assert breaker_before["state"] == "open"

    assert_processing_deferred(
        pipeline, classifier, conn, mail,
        "RETRY_NOT_DUE",
    )

    assert classifier.calls == 1
    assert dict(stored(conn)) == before
    assert breaker.snapshot() == breaker_before

    assert_retry_delay(stored(conn), 300)

    # Advance both clocks to the exact retry boundary.
    advance_retry(recovery_clock, conn)

    classifier.failure = None

    assert pipeline.ingest(mail) == []
    assert classifier.calls == 2

    recovered = stored(conn)

    assert recovered["recovery_state"] == "COMPLETED"
    assert recovered["processed_at"] is not None
    assert recovered["error"] is None
    assert recovered["error_code"] is None
    assert recovered["next_retry_at"] is None
    assert recovered["attempt_count"] == 0
    assert breaker.snapshot()["state"] == "closed"

    assert_no_tasks(conn)


def test_generic_failure_is_sanitized(environment):
    pipeline, classifier, conn, mail = environment

    classifier.failure = RuntimeError(
        "PRIVATE_SYNTHETIC_EXCEPTION_MARKER"
    )

    with pytest.raises(RuntimeError):
        pipeline.ingest(mail)

    row = stored(conn)

    assert row["error_code"] == "PROCESSING_ERROR"
    assert row["recovery_state"] == "RETRY_WAIT"
    assert row["attempt_count"] == 1

    assert "PRIVATE_SYNTHETIC" not in row["error"]

    assert_no_tasks(conn)


def test_invalid_metadata_requires_review(
    environment, recovery_clock
):
    pipeline, classifier, conn, mail = environment

    classifier.failure = AIClassificationError(
        "AI_TIMEOUT"
    )

    with pytest.raises(AIClassificationError):
        pipeline.ingest(mail)

    with conn:
        conn.execute(
            "UPDATE emails SET to_json=?",
            ("invalid synthetic JSON",),
        )

    classifier.failure = None

    calls_before = classifier.calls

    assert_processing_deferred(
        pipeline, classifier, conn, mail,
        "RETRY_NOT_DUE",
    )

    advance_retry(recovery_clock, conn)

    with pytest.raises(EmailRecoveryError):
        pipeline.ingest(mail)

    row = stored(conn)

    assert row["recovery_state"] == "REVIEW_REQUIRED"
    assert row["error_code"] == "RECOVERY_METADATA_INVALID"
    assert row["next_retry_at"] is None
    assert row["processed_at"] is None
    assert classifier.calls == calls_before

    assert_no_tasks(conn)


def test_successful_recovery_clears_error(
    environment, recovery_clock
):
    pipeline, classifier, conn, mail = environment

    classifier.failure = AIClassificationError(
        "AI_INVALID_RESPONSE"
    )

    with pytest.raises(AIClassificationError):
        pipeline.ingest(mail)

    assert stored(conn)["attempt_count"] == 1

    classifier.failure = None

    assert_processing_deferred(
        pipeline, classifier, conn, mail,
        "RETRY_NOT_DUE",
    )

    advance_retry(recovery_clock, conn)

    assert pipeline.ingest(mail) == []
    assert classifier.calls == 2

    row = stored(conn)

    assert row["recovery_state"] == "COMPLETED"
    assert row["processed_at"] is not None
    assert row["error"] is None
    assert row["error_code"] is None
    assert row["next_retry_at"] is None

    # Preserve the historical individual failure count.
    assert row["attempt_count"] == 1

    assert_no_tasks(conn)


def test_completed_email_is_not_classified_again(
    environment
):
    pipeline, classifier, conn, mail = environment

    pipeline.ingest(mail)

    before = dict(stored(conn))

    classifier.failure = RuntimeError(
        "Unexpected repeated classification"
    )

    assert pipeline.ingest(mail) == []
    assert classifier.calls == 1
    assert dict(stored(conn)) == before

    assert_no_tasks(conn)


def test_interrupted_processing_retains_metadata(
    environment
):
    pipeline, classifier, conn, mail = environment

    classifier.failure = KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        pipeline.ingest(mail)

    row = stored(conn)

    assert row["recovery_state"] == "PENDING"
    assert row["processed_at"] is None
    assert row["recovery_version"] == 1
    assert reconstruct_email(row) == mail

    assert_no_tasks(conn)


def test_legacy_processed_error_survives_interruption(
    environment
):
    pipeline, classifier, conn, mail = environment

    with conn:
        conn.execute(
            """INSERT INTO emails(
                message_id, thread_id, sender,
                sender_name, recipients, subject,
                received_at, body, processed_at, error
            ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                mail.message_id,
                mail.thread_id,
                mail.sender,
                mail.sender_name,
                ", ".join(mail.all_recipients),
                mail.subject,
                mail.received_at.isoformat(),
                mail.body,
                "2026-11-26 10:00:00",
                "Historical synthetic failure",
            ),
        )

    classifier.failure = KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        pipeline.ingest(mail)

    row = stored(conn)

    assert row["recovery_version"] == 1
    assert row["recovery_state"] == "PENDING"
    assert reconstruct_email(row) == mail

    # Historical failed emails must remain recoverable.
    assert row["processed_at"] is None
