"""Deterministic retry policy for durable email recovery."""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


PENDING = "PENDING"
RETRY_WAIT = "RETRY_WAIT"
BLOCKED = "BLOCKED"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
COMPLETED = "COMPLETED"

MAX_INDIVIDUAL_FAILURES = 3
INDIVIDUAL_BASE_SECONDS = 60
SERVICE_BASE_SECONDS = 60
BUSY_RETRY_SECONDS = 15

TEMPORARY_SERVICE_ERRORS = frozenset({
    "AI_RATE_LIMIT",
    "AI_TIMEOUT",
    "AI_CONNECTION",
    "AI_OVERLOADED",
    "AI_SERVER_ERROR",
    "AI_CIRCUIT_OPEN",
})

BLOCKING_ERRORS = frozenset({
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
})

INDIVIDUAL_RETRY_ERRORS = frozenset({
    "AI_INVALID_RESPONSE",
    "AI_UNEXPECTED",
    "PROCESSING_ERROR",
})

IMMEDIATE_REVIEW_ERRORS = frozenset({
    "AI_REFUSAL",
    "AI_CONTENT_TOO_LARGE",
    "AI_OUTPUT_LIMIT",
    "AI_BAD_REQUEST",
    "RECOVERY_METADATA_INVALID",
})


@dataclass(frozen=True)
class RecoveryDecision:
    state: str
    attempt_count: int
    next_retry_at: str | None
    error_code: str


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(
            "Recovery timestamps require timezone information"
        )

    return value.astimezone(timezone.utc).isoformat(
        timespec="microseconds"
    )


def _retry_timestamp(now, seconds):
    try:
        return utc_timestamp(
            now + timedelta(seconds=seconds)
        )
    except OverflowError:
        return utc_timestamp(
            datetime.max.replace(tzinfo=timezone.utc)
        )


def _valid_delay(value):
    if isinstance(value, bool):
        return None

    if not isinstance(value, (int, float)):
        return None

    try:
        if math.isfinite(value) and value >= 0:
            return value
    except OverflowError:
        pass

    return None


def decide_failure(
    error_code: str,
    attempt_count: int,
    *,
    now: datetime | None = None,
    retry_after: float | None = None,
) -> RecoveryDecision:
    """Determine the next state without performing any I/O."""

    if type(attempt_count) is not int or attempt_count < 0:
        raise ValueError("Invalid individual failure count")

    now = utc_now() if now is None else now

    # Validate the clock even when no retry is scheduled.
    utc_timestamp(now)

    if error_code in BLOCKING_ERRORS:
        return RecoveryDecision(
            BLOCKED,
            attempt_count,
            None,
            error_code,
        )

    if error_code in IMMEDIATE_REVIEW_ERRORS:
        return RecoveryDecision(
            REVIEW_REQUIRED,
            attempt_count,
            None,
            error_code,
        )

    if error_code == "AI_CIRCUIT_BUSY":
        delay = BUSY_RETRY_SECONDS

        supplied = _valid_delay(retry_after)

        if supplied is not None:
            delay = max(delay, supplied)

        return RecoveryDecision(
            RETRY_WAIT,
            attempt_count,
            _retry_timestamp(now, delay),
            error_code,
        )

    if error_code in TEMPORARY_SERVICE_ERRORS:
        delay = SERVICE_BASE_SECONDS

        supplied = _valid_delay(retry_after)

        if supplied is not None:
            delay = max(delay, supplied)

        return RecoveryDecision(
            RETRY_WAIT,
            attempt_count,
            _retry_timestamp(now, delay),
            error_code,
        )

    if error_code in INDIVIDUAL_RETRY_ERRORS:
        failures = min(
            attempt_count + 1,
            MAX_INDIVIDUAL_FAILURES,
        )

        if failures >= MAX_INDIVIDUAL_FAILURES:
            return RecoveryDecision(
                REVIEW_REQUIRED,
                failures,
                None,
                error_code,
            )

        delay = INDIVIDUAL_BASE_SECONDS * (
            2 ** (failures - 1)
        )

        return RecoveryDecision(
            RETRY_WAIT,
            failures,
            _retry_timestamp(now, delay),
            error_code,
        )

    # Unknown failures must not trigger unlimited retries
    # or expose arbitrary exception text.
    return RecoveryDecision(
        REVIEW_REQUIRED,
        attempt_count,
        None,
        "RECOVERY_UNKNOWN_ERROR",
    )
