"""Independent tests for stored-email eligibility."""

from copy import deepcopy
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

import pytest

from mailtracker import recovery_eligibility
from mailtracker.recovery_eligibility import (
    EligibilityDecision,
    evaluate_eligibility,
)
from mailtracker.recovery_policy import (
    decide_failure,
    utc_timestamp,
)

NOW = datetime(
    2026, 11, 27, 12, 0, 0,
    tzinfo=timezone.utc,
)


def record(**changes):
    row = {
        "processed_at": None,
        "error": None,
        "recovery_version": 1,
        "recovery_state": "PENDING",
        "attempt_count": 0,
        "next_retry_at": None,
    }
    row.update(changes)
    return row


@pytest.mark.parametrize("attempts", [0, 1, 2])
def test_pending_is_eligible(attempts):
    decision = evaluate_eligibility(
        record(attempt_count=attempts),
        now=NOW,
    )

    assert decision == EligibilityDecision(
        True, "READY"
    )


@pytest.mark.parametrize(
    "offset, eligible, reason",
    [
        (-1, True, "RETRY_DUE"),
        (0, True, "RETRY_DUE"),
        (1, False, "RETRY_NOT_DUE"),
    ],
)
def test_retry_boundary(offset, eligible, reason):
    timestamp = utc_timestamp(
        NOW + timedelta(microseconds=offset)
    )

    decision = evaluate_eligibility(
        record(
            recovery_state="RETRY_WAIT",
            next_retry_at=timestamp,
            attempt_count=1,
        ),
        now=NOW,
    )

    assert decision.eligible is eligible
    assert decision.reason == reason
    assert decision.next_retry_at == timestamp


@pytest.mark.parametrize(
    "state, reason",
    [
        ("BLOCKED", "RECOVERY_BLOCKED"),
        ("REVIEW_REQUIRED", "MANUAL_REVIEW_REQUIRED"),
    ],
)
def test_terminal_states(state, reason):
    decision = evaluate_eligibility(
        record(recovery_state=state),
        now=NOW,
    )

    assert decision == EligibilityDecision(
        False, reason
    )


@pytest.mark.parametrize("version", [0, 1, 2])
def test_completed_records_are_protected(version):
    decision = evaluate_eligibility(
        record(
            recovery_version=version,
            recovery_state="COMPLETED",
            processed_at="2026-11-27 11:00:00",
        ),
        now=NOW,
    )

    assert decision == EligibilityDecision(
        False, "ALREADY_COMPLETED"
    )


@pytest.mark.parametrize(
    "version, reason",
    [
        (0, "LEGACY_METADATA_REQUIRED"),
        (2, "UNSUPPORTED_RECOVERY_VERSION"),
        (-1, "UNSUPPORTED_RECOVERY_VERSION"),
        (999, "UNSUPPORTED_RECOVERY_VERSION"),
        (None, "INVALID_RECOVERY_VERSION"),
        ("1", "INVALID_RECOVERY_VERSION"),
        (True, "INVALID_RECOVERY_VERSION"),
        (1.0, "INVALID_RECOVERY_VERSION"),
    ],
)
def test_recovery_version_validation(version, reason):
    decision = evaluate_eligibility(
        record(recovery_version=version),
        now=NOW,
    )

    assert decision == EligibilityDecision(
        False, reason
    )


@pytest.mark.parametrize(
    "attempts",
    [-1, None, "1", True, 1.0],
)
def test_invalid_attempt_counts(attempts):
    decision = evaluate_eligibility(
        record(attempt_count=attempts),
        now=NOW,
    )

    assert decision == EligibilityDecision(
        False, "INVALID_ATTEMPT_COUNT"
    )


@pytest.mark.parametrize("attempts", [3, 4, 100])
def test_failure_limit(attempts):
    decision = evaluate_eligibility(
        record(attempt_count=attempts),
        now=NOW,
    )

    assert decision == EligibilityDecision(
        False, "FAILURE_LIMIT_REACHED"
    )


@pytest.mark.parametrize(
    "state",
    [None, "", "UNKNOWN", "PROCESSING", "pending"],
)
def test_unknown_states(state):
    decision = evaluate_eligibility(
        record(recovery_state=state),
        now=NOW,
    )

    assert decision == EligibilityDecision(
        False, "UNKNOWN_RECOVERY_STATE"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"recovery_state": "COMPLETED"},
        {
            "processed_at": "2026-11-27 11:00:00",
            "error": "Historical failure",
        },
        {"processed_at": ""},
        {"next_retry_at": "2026-11-27T12:00:00+00:00"},
    ],
)
def test_inconsistent_records(changes):
    decision = evaluate_eligibility(
        record(**changes),
        now=NOW,
    )

    assert decision == EligibilityDecision(
        False, "INVALID_RECOVERY_RECORD"
    )


@pytest.mark.parametrize(
    "timestamp",
    [
        None,
        "",
        "invalid",
        "2026-11-27",
        "2026-11-27T12:00:00",
        "2026-02-30T12:00:00+00:00",
        "2026-11-27T25:00:00+00:00",
        123,
        True,
    ],
)
def test_invalid_retry_timestamps(timestamp):
    decision = evaluate_eligibility(
        record(
            recovery_state="RETRY_WAIT",
            next_retry_at=timestamp,
        ),
        now=NOW,
    )

    assert decision == EligibilityDecision(
        False, "INVALID_RETRY_TIMESTAMP"
    )


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-11-27T12:00:00Z",
        "2026-11-27T14:00:00+02:00",
        "2026-11-27T07:00:00-05:00",
    ],
)
def test_timezone_normalization(timestamp):
    decision = evaluate_eligibility(
        record(
            recovery_state="RETRY_WAIT",
            next_retry_at=timestamp,
        ),
        now=NOW,
    )

    assert decision.eligible is True
    assert decision.reason == "RETRY_DUE"
    assert decision.next_retry_at == utc_timestamp(NOW)


@pytest.mark.parametrize(
    "field",
    [
        "processed_at",
        "error",
        "recovery_version",
        "recovery_state",
        "attempt_count",
        "next_retry_at",
    ],
)
def test_missing_fields(field):
    row = record()
    del row[field]

    decision = evaluate_eligibility(
        row,
        now=NOW,
    )

    assert decision == EligibilityDecision(
        False, "INVALID_RECOVERY_RECORD"
    )


def test_naive_clock_rejected():
    with pytest.raises(ValueError):
        evaluate_eligibility(
            record(),
            now=NOW.replace(tzinfo=None),
        )


def test_default_clock(monkeypatch):
    monkeypatch.setattr(
        recovery_eligibility,
        "utc_now",
        lambda: NOW,
    )

    decision = evaluate_eligibility(
        record(
            recovery_state="RETRY_WAIT",
            next_retry_at=utc_timestamp(
                NOW + timedelta(seconds=60)
            ),
        )
    )

    assert decision.eligible is False
    assert decision.reason == "RETRY_NOT_DUE"


def test_input_record_unchanged():
    row = record(
        recovery_state="RETRY_WAIT",
        next_retry_at=utc_timestamp(NOW),
        attempt_count=2,
    )

    original = deepcopy(row)

    evaluate_eligibility(row, now=NOW)

    assert row == original


def test_decision_is_immutable():
    decision = evaluate_eligibility(
        record(),
        now=NOW,
    )

    with pytest.raises(FrozenInstanceError):
        decision.eligible = False


@pytest.mark.parametrize(
    "code",
    [
        "AI_RATE_LIMIT",
        "AI_TIMEOUT",
        "AI_INVALID_RESPONSE",
        "PROCESSING_ERROR",
        "AI_CIRCUIT_BUSY",
    ],
)
def test_retry_policy_compatibility(code):
    failure = decide_failure(
        code,
        0,
        now=NOW,
    )

    assert failure.state == "RETRY_WAIT"

    row = record(
        recovery_state=failure.state,
        attempt_count=failure.attempt_count,
        next_retry_at=failure.next_retry_at,
    )

    before = evaluate_eligibility(
        row,
        now=NOW,
    )

    assert before.eligible is False
    assert before.reason == "RETRY_NOT_DUE"

    due = datetime.fromisoformat(
        failure.next_retry_at
    )

    after = evaluate_eligibility(
        row,
        now=due,
    )

    assert after.eligible is True
    assert after.reason == "RETRY_DUE"


@pytest.mark.parametrize(
    "code, expected_reason",
    [
        ("AI_AUTHENTICATION", "RECOVERY_BLOCKED"),
        ("AI_SPEND_LIMIT", "RECOVERY_BLOCKED"),
        ("AI_REFUSAL", "MANUAL_REVIEW_REQUIRED"),
        ("AI_BAD_REQUEST", "MANUAL_REVIEW_REQUIRED"),
    ],
)
def test_terminal_policy_compatibility(
    code, expected_reason
):
    failure = decide_failure(
        code,
        0,
        now=NOW,
    )

    decision = evaluate_eligibility(
        record(
            recovery_state=failure.state,
            attempt_count=failure.attempt_count,
            next_retry_at=failure.next_retry_at,
        ),
        now=NOW + timedelta(days=30),
    )

    assert decision.eligible is False
    assert decision.reason == expected_reason


def test_exhausted_retry_policy():
    failure = decide_failure(
        "AI_INVALID_RESPONSE",
        2,
        now=NOW,
    )

    assert failure.attempt_count == 3
    assert failure.state == "REVIEW_REQUIRED"

    decision = evaluate_eligibility(
        record(
            recovery_state=failure.state,
            attempt_count=failure.attempt_count,
        ),
        now=NOW + timedelta(days=30),
    )

    assert decision == EligibilityDecision(
        False, "MANUAL_REVIEW_REQUIRED"
    )


def test_legacy_failed_record_requires_metadata():
    decision = evaluate_eligibility(
        record(
            recovery_version=0,
            recovery_state=None,
            processed_at="2026-11-27 11:00:00",
            error="Historical failure",
        ),
        now=NOW,
    )

    assert decision == EligibilityDecision(
        False, "LEGACY_METADATA_REQUIRED"
    )


def test_upgraded_legacy_record_is_eligible():
    decision = evaluate_eligibility(
        record(error="Historical failure"),
        now=NOW,
    )

    assert decision == EligibilityDecision(
        True, "READY"
    )


def test_retry_wait_at_failure_limit():
    decision = evaluate_eligibility(
        record(
            recovery_state="RETRY_WAIT",
            attempt_count=3,
            next_retry_at=utc_timestamp(NOW),
        ),
        now=NOW,
    )

    assert decision == EligibilityDecision(
        False, "FAILURE_LIMIT_REACHED"
    )


def test_non_utc_caller_clock():
    local_now = NOW.astimezone(
        timezone(timedelta(hours=2))
    )

    decision = evaluate_eligibility(
        record(
            recovery_state="RETRY_WAIT",
            next_retry_at=utc_timestamp(NOW),
        ),
        now=local_now,
    )

    assert decision.eligible is True
    assert decision.reason == "RETRY_DUE"


def test_sqlite_row_compatibility():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row

    try:
        row = conn.execute(
            """SELECT
                NULL AS processed_at,
                NULL AS error,
                1 AS recovery_version,
                'PENDING' AS recovery_state,
                0 AS attempt_count,
                NULL AS next_retry_at"""
        ).fetchone()

        decision = evaluate_eligibility(
            row,
            now=NOW,
        )

        assert decision == EligibilityDecision(
            True, "READY"
        )

    finally:
        conn.close()
