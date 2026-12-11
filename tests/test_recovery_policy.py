"""Offline regression tests for durable email retry decisions."""

from datetime import datetime, timedelta, timezone

import pytest

from mailtracker.recovery_policy import (
    BLOCKED,
    COMPLETED,
    PENDING,
    RETRY_WAIT,
    REVIEW_REQUIRED,
    decide_failure,
    utc_timestamp,
)


NOW = datetime(
    2026, 11, 27, 10, 0, 0,
    tzinfo=timezone.utc,
)


def expected_time(seconds):
    return (
        NOW + timedelta(seconds=seconds)
    ).isoformat(timespec="microseconds")


def test_recovery_states_are_distinct():
    assert len({
        PENDING,
        RETRY_WAIT,
        BLOCKED,
        REVIEW_REQUIRED,
        COMPLETED,
    }) == 5


@pytest.mark.parametrize("code", [
    "AI_RATE_LIMIT",
    "AI_TIMEOUT",
    "AI_CONNECTION",
    "AI_OVERLOADED",
    "AI_SERVER_ERROR",
    "AI_CIRCUIT_OPEN",
])
def test_service_failure_preserves_allowance(code):
    result = decide_failure(
        code, 2, now=NOW
    )

    assert result.state == RETRY_WAIT
    assert result.attempt_count == 2
    assert result.next_retry_at == expected_time(60)
    assert result.error_code == code


@pytest.mark.parametrize("code", [
    "AI_MISSING_CREDENTIALS",
    "AI_CREDENTIALS",
    "AI_AUTHENTICATION",
    "AI_PERMISSION",
    "AI_SPEND_LIMIT",
    "AI_ORG_HOLD",
    "AI_NOT_FOUND",
    "AI_NO_ELIGIBLE_STAFF",
    "AI_INITIALIZATION",
    "AI_CIRCUIT_BLOCKED",
])
def test_configuration_failures_are_blocked(code):
    result = decide_failure(
        code, 1, now=NOW
    )

    assert result.state == BLOCKED
    assert result.attempt_count == 1
    assert result.next_retry_at is None
    assert result.error_code == code


@pytest.mark.parametrize("code", [
    "AI_REFUSAL",
    "AI_CONTENT_TOO_LARGE",
    "AI_OUTPUT_LIMIT",
    "AI_BAD_REQUEST",
    "RECOVERY_METADATA_INVALID",
])
def test_immediate_manual_review(code):
    result = decide_failure(
        code, 1, now=NOW
    )

    assert result.state == REVIEW_REQUIRED
    assert result.attempt_count == 1
    assert result.next_retry_at is None
    assert result.error_code == code


@pytest.mark.parametrize("code", [
    "AI_INVALID_RESPONSE",
    "AI_UNEXPECTED",
    "PROCESSING_ERROR",
])
def test_individual_failure_limit(code):
    first = decide_failure(
        code, 0, now=NOW
    )

    assert first.state == RETRY_WAIT
    assert first.attempt_count == 1
    assert first.next_retry_at == expected_time(60)

    second = decide_failure(
        code, first.attempt_count, now=NOW
    )

    assert second.state == RETRY_WAIT
    assert second.attempt_count == 2
    assert second.next_retry_at == expected_time(120)

    third = decide_failure(
        code, second.attempt_count, now=NOW
    )

    assert third.state == REVIEW_REQUIRED
    assert third.attempt_count == 3
    assert third.next_retry_at is None

    fourth = decide_failure(
        code, third.attempt_count, now=NOW
    )

    assert fourth.state == REVIEW_REQUIRED
    assert fourth.attempt_count == 3
    assert fourth.next_retry_at is None


def test_repeated_service_outage_does_not_exhaust_allowance():
    count = 2

    for _ in range(100):
        result = decide_failure(
            "AI_RATE_LIMIT", count, now=NOW
        )

        assert result.state == RETRY_WAIT
        count = result.attempt_count

    assert count == 2


def test_mixed_service_and_individual_failures():
    first = decide_failure(
        "AI_INVALID_RESPONSE", 0, now=NOW
    )

    outage = decide_failure(
        "AI_TIMEOUT",
        first.attempt_count,
        now=NOW,
    )

    second = decide_failure(
        "PROCESSING_ERROR",
        outage.attempt_count,
        now=NOW,
    )

    assert first.attempt_count == 1
    assert outage.attempt_count == 1
    assert second.attempt_count == 2
    assert second.next_retry_at == expected_time(120)


def test_circuit_busy_does_not_consume_allowance():
    result = decide_failure(
        "AI_CIRCUIT_BUSY", 2, now=NOW
    )

    assert result.state == RETRY_WAIT
    assert result.attempt_count == 2
    assert result.next_retry_at == expected_time(15)


@pytest.mark.parametrize(
    "code,supplied,expected",
    [
        ("AI_RATE_LIMIT", 120, 120),
        ("AI_RATE_LIMIT", 1800, 1800),
        ("AI_RATE_LIMIT", 10, 60),
        ("AI_RATE_LIMIT", 0, 60),
        ("AI_CIRCUIT_OPEN", 900, 900),
        ("AI_CIRCUIT_BUSY", 45, 45),
        ("AI_CIRCUIT_BUSY", 5, 15),
        ("AI_TIMEOUT", 60.5, 60.5),
    ],
)
def test_retry_delay_respects_minimum_and_longer_cooldown(
    code, supplied, expected
):
    result = decide_failure(
        code,
        1,
        now=NOW,
        retry_after=supplied,
    )

    assert result.state == RETRY_WAIT
    assert result.attempt_count == 1
    assert result.next_retry_at == expected_time(expected)


@pytest.mark.parametrize("invalid", [
    None,
    -1,
    float("nan"),
    float("inf"),
    float("-inf"),
    "120",
    True,
    False,
    {},
    [],
    10 ** 1000,
])
def test_invalid_retry_delay_uses_safe_default(invalid):
    result = decide_failure(
        "AI_RATE_LIMIT",
        0,
        now=NOW,
        retry_after=invalid,
    )

    assert result.next_retry_at == expected_time(60)


def test_extremely_long_retry_delay_does_not_overflow():
    result = decide_failure(
        "AI_RATE_LIMIT",
        0,
        now=NOW,
        retry_after=1e100,
    )

    assert result.state == RETRY_WAIT
    assert result.next_retry_at == (
        datetime.max.replace(
            tzinfo=timezone.utc
        ).isoformat(timespec="microseconds")
    )


def test_unknown_error_is_sanitized():
    result = decide_failure(
        "PRIVATE_SYNTHETIC_EXCEPTION_MARKER",
        1,
        now=NOW,
    )

    assert result.state == REVIEW_REQUIRED
    assert result.attempt_count == 1
    assert result.next_retry_at is None
    assert result.error_code == "RECOVERY_UNKNOWN_ERROR"
    assert "PRIVATE_SYNTHETIC" not in repr(result)


@pytest.mark.parametrize("invalid", [
    -1,
    1.5,
    "1",
    None,
    True,
    False,
])
def test_invalid_failure_count_rejected(invalid):
    with pytest.raises(
        ValueError,
        match="Invalid individual failure count",
    ):
        decide_failure(
            "AI_TIMEOUT", invalid, now=NOW
        )


def test_timezone_normalization():
    local = datetime(
        2026, 11, 27, 12, 0, 0,
        tzinfo=timezone(timedelta(hours=2)),
    )

    assert utc_timestamp(local) == (
        "2026-11-27T10:00:00.000000+00:00"
    )

    result = decide_failure(
        "AI_TIMEOUT", 0, now=local
    )

    assert result.next_retry_at == expected_time(60)


@pytest.mark.parametrize("code", [
    "AI_TIMEOUT",
    "AI_AUTHENTICATION",
    "AI_REFUSAL",
])
def test_naive_clock_rejected(code):
    with pytest.raises(
        ValueError,
        match="timezone information",
    ):
        decide_failure(
            code,
            0,
            now=NOW.replace(tzinfo=None),
        )


def test_retry_timestamps_sort_chronologically():
    timestamps = [
        expected_time(120),
        expected_time(15),
        expected_time(60),
    ]

    assert sorted(timestamps) == [
        expected_time(15),
        expected_time(60),
        expected_time(120),
    ]


def test_default_clock_is_timezone_aware():
    before = datetime.now(timezone.utc)

    result = decide_failure(
        "AI_TIMEOUT", 0
    )

    after = datetime.now(timezone.utc)

    scheduled = datetime.fromisoformat(
        result.next_retry_at
    )

    assert scheduled.utcoffset() == timedelta(0)

    assert (
        before + timedelta(seconds=60)
        <= scheduled
        <= after + timedelta(seconds=60)
    )
