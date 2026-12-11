"""Persistent ownership of stored email processing attempts."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from .recovery_eligibility import evaluate_eligibility
from .recovery_policy import utc_now, utc_timestamp


DEFAULT_RESERVATION_SECONDS = 600


@dataclass(frozen=True)
class Reservation:
    email_id: int
    token: str
    reserved_at: str
    expires_at: str


@dataclass(frozen=True)
class ReservationDecision:
    acquired: bool
    reason: str
    reservation: Reservation | None = None
    next_retry_at: str | None = None


def _validate_duration(seconds: int) -> None:
    if type(seconds) is not int or seconds <= 0:
        raise ValueError("Invalid reservation duration")


def _require_idle_connection(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        raise RuntimeError(
            "Reservation operation requires an idle connection"
        )


def _timestamps(
    now: datetime,
    seconds: int,
) -> tuple[str, str]:
    _validate_duration(seconds)

    started = utc_timestamp(now)

    expires = utc_timestamp(
        now + timedelta(seconds=seconds)
    )

    return started, expires


def _valid_stored_times(row) -> bool:
    try:
        started = row["reserved_at"]
        expires = row["expires_at"]

        if not isinstance(started, str):
            return False

        if not isinstance(expires, str):
            return False

        if utc_timestamp(
            datetime.fromisoformat(started)
        ) != started:
            return False

        if utc_timestamp(
            datetime.fromisoformat(expires)
        ) != expires:
            return False

        return expires > started

    except (ValueError, TypeError, OverflowError):
        return False


def acquire_reservation(
    conn: sqlite3.Connection,
    email_id: int,
    *,
    seconds: int = DEFAULT_RESERVATION_SECONDS,
    now: datetime | None = None,
) -> ReservationDecision:
    """Atomically evaluate eligibility and acquire ownership."""

    _require_idle_connection(conn)
    _validate_duration(seconds)

    with conn:
        conn.execute("BEGIN IMMEDIATE")

        current = utc_now() if now is None else now

        started, expires = _timestamps(
            current, seconds
        )

        email = conn.execute(
            "SELECT * FROM emails WHERE id=?",
            (email_id,),
        ).fetchone()

        if email is None:
            return ReservationDecision(
                False, "EMAIL_NOT_FOUND"
            )

        eligibility = evaluate_eligibility(
            email, now=current
        )

        if not eligibility.eligible:
            return ReservationDecision(
                False,
                eligibility.reason,
                next_retry_at=eligibility.next_retry_at,
            )

        existing = conn.execute(
            "SELECT * FROM email_processing_reservations "
            "WHERE email_id=?",
            (email_id,),
        ).fetchone()

        if existing is not None:
            if not _valid_stored_times(existing):
                return ReservationDecision(
                    False, "INVALID_RESERVATION_RECORD"
                )

            if existing["expires_at"] > started:
                return ReservationDecision(
                    False,
                    "ALREADY_RESERVED",
                    next_retry_at=existing["expires_at"],
                )

            conn.execute(
                "DELETE FROM email_processing_reservations "
                "WHERE email_id=? AND reservation_token=?",
                (
                    email_id,
                    existing["reservation_token"],
                ),
            )

        token = uuid4().hex

        conn.execute(
            "INSERT INTO email_processing_reservations "
            "(email_id, reservation_token, reserved_at, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (email_id, token, started, expires),
        )

        return ReservationDecision(
            True,
            "RESERVATION_ACQUIRED",
            reservation=Reservation(
                email_id, token, started, expires
            ),
        )


def owns_reservation(
    conn: sqlite3.Connection,
    email_id: int,
    token: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Check ownership inside an existing transaction."""

    if not conn.in_transaction:
        raise RuntimeError(
            "Ownership verification requires a transaction"
        )

    current = utc_timestamp(
        utc_now() if now is None else now
    )

    row = conn.execute(
        "SELECT * FROM email_processing_reservations "
        "WHERE email_id=? AND reservation_token=?",
        (email_id, token),
    ).fetchone()

    return (
        row is not None
        and _valid_stored_times(row)
        and row["reserved_at"] <= current
        and row["expires_at"] > current
    )


def renew_reservation(
    conn: sqlite3.Connection,
    email_id: int,
    token: str,
    *,
    seconds: int = DEFAULT_RESERVATION_SECONDS,
    now: datetime | None = None,
) -> bool:
    """Extend ownership without reviving an expired reservation."""

    _require_idle_connection(conn)
    _validate_duration(seconds)

    with conn:
        conn.execute("BEGIN IMMEDIATE")

        current = utc_now() if now is None else now

        _, expires = _timestamps(current, seconds)

        if not owns_reservation(
            conn, email_id, token, now=current
        ):
            return False

        conn.execute(
            "UPDATE email_processing_reservations "
            "SET expires_at=MAX(expires_at, ?) "
            "WHERE email_id=? AND reservation_token=?",
            (expires, email_id, token),
        )

        return True


def release_reservation_in_transaction(
    conn: sqlite3.Connection,
    email_id: int,
    token: str,
) -> bool:
    """Release only the matching token without committing."""

    if not conn.in_transaction:
        raise RuntimeError(
            "Reservation release requires a transaction"
        )

    result = conn.execute(
        "DELETE FROM email_processing_reservations "
        "WHERE email_id=? AND reservation_token=?",
        (email_id, token),
    )

    return result.rowcount == 1


def release_reservation(
    conn: sqlite3.Connection,
    email_id: int,
    token: str,
) -> bool:
    """Release ownership in a standalone transaction."""

    _require_idle_connection(conn)

    with conn:
        conn.execute("BEGIN IMMEDIATE")

        return release_reservation_in_transaction(
            conn, email_id, token
        )
