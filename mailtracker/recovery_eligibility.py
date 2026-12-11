"""Side-effect-free eligibility policy for stored emails."""

from dataclasses import dataclass
from datetime import datetime, timezone

from .email_recovery import RECOVERY_VERSION
from .recovery_policy import (
    PENDING,
    RETRY_WAIT,
    BLOCKED,
    REVIEW_REQUIRED,
    COMPLETED,
    MAX_INDIVIDUAL_FAILURES,
    utc_now,
    utc_timestamp,
)


@dataclass(frozen=True)
class EligibilityDecision:
    eligible: bool
    reason: str
    next_retry_at: str | None = None


def evaluate_eligibility(
    row,
    *,
    now: datetime | None = None,
) -> EligibilityDecision:
    """Determine whether a stored email may be processed.

    This function does not modify database records,
    reserve processing rights or invoke classification.
    """

    now = utc_now() if now is None else now

    # Reject an invalid caller-supplied clock.
    utc_timestamp(now)
    now = now.astimezone(timezone.utc)

    try:
        processed_at = row["processed_at"]
        error = row["error"]
        version = row["recovery_version"]
        state = row["recovery_state"]
        attempts = row["attempt_count"]
        next_retry = row["next_retry_at"]

    except (KeyError, IndexError, TypeError):
        return EligibilityDecision(
            False,
            "INVALID_RECOVERY_RECORD",
        )

    # Preserve completed historical records, including
    # records created before recovery metadata existed.
    if processed_at and not error:
        return EligibilityDecision(
            False,
            "ALREADY_COMPLETED",
        )

    if type(version) is not int:
        return EligibilityDecision(
            False,
            "INVALID_RECOVERY_VERSION",
        )

    if version == 0:
        return EligibilityDecision(
            False,
            "LEGACY_METADATA_REQUIRED",
        )

    if version != RECOVERY_VERSION:
        return EligibilityDecision(
            False,
            "UNSUPPORTED_RECOVERY_VERSION",
        )

    # A recoverable record must not retain a completion
    # timestamp from an earlier failed attempt.
    if processed_at is not None:
        return EligibilityDecision(
            False,
            "INVALID_RECOVERY_RECORD",
        )

    if type(attempts) is not int or attempts < 0:
        return EligibilityDecision(
            False,
            "INVALID_ATTEMPT_COUNT",
        )

    if state == BLOCKED:
        return EligibilityDecision(
            False,
            "RECOVERY_BLOCKED",
        )

    if state == REVIEW_REQUIRED:
        return EligibilityDecision(
            False,
            "MANUAL_REVIEW_REQUIRED",
        )

    # COMPLETED without a valid completion timestamp
    # is inconsistent and must not be retried.
    if state == COMPLETED:
        return EligibilityDecision(
            False,
            "INVALID_RECOVERY_RECORD",
        )

    if state not in (PENDING, RETRY_WAIT):
        return EligibilityDecision(
            False,
            "UNKNOWN_RECOVERY_STATE",
        )

    if attempts >= MAX_INDIVIDUAL_FAILURES:
        return EligibilityDecision(
            False,
            "FAILURE_LIMIT_REACHED",
        )

    if state == PENDING:
        if next_retry is not None:
            return EligibilityDecision(
                False,
                "INVALID_RECOVERY_RECORD",
            )

        return EligibilityDecision(
            True,
            "READY",
        )

    # RETRY_WAIT must have a valid, timezone-aware
    # retry timestamp. Invalid data must fail closed.
    if not isinstance(next_retry, str):
        return EligibilityDecision(
            False,
            "INVALID_RETRY_TIMESTAMP",
        )

    try:
        retry_at = datetime.fromisoformat(next_retry)
        canonical = utc_timestamp(retry_at)
        retry_at = retry_at.astimezone(timezone.utc)

    except (ValueError, TypeError, OverflowError):
        return EligibilityDecision(
            False,
            "INVALID_RETRY_TIMESTAMP",
        )

    if now < retry_at:
        return EligibilityDecision(
            False,
            "RETRY_NOT_DUE",
            canonical,
        )

    return EligibilityDecision(
        True,
        "RETRY_DUE",
        canonical,
    )
