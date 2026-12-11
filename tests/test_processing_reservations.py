"""Offline tests for persistent email processing reservations."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest

from mailtracker import db
from mailtracker.processing_reservations import (
    acquire_reservation,
    owns_reservation,
    renew_reservation,
    release_reservation,
    release_reservation_in_transaction,
)
from mailtracker.recovery_policy import utc_timestamp


NOW = datetime(
    2026, 11, 27, 12, 0,
    tzinfo=timezone.utc,
)


def later(seconds):
    return NOW + timedelta(seconds=seconds)


def add_email(conn, message_id="synthetic@example.test"):
    with conn:
        cursor = conn.execute(
            "INSERT INTO emails("
            "message_id, recovery_version, recovery_state"
            ") VALUES (?, 1, 'PENDING')",
            (message_id,),
        )

    return cursor.lastrowid


def reservation_row(conn, email_id):
    row = conn.execute(
        "SELECT * FROM email_processing_reservations "
        "WHERE email_id=?",
        (email_id,),
    ).fetchone()

    return dict(row) if row is not None else None


def email_row(conn, email_id):
    return dict(conn.execute(
        "SELECT * FROM emails WHERE id=?",
        (email_id,),
    ).fetchone())


@pytest.fixture
def environment():
    conn = db.connect(":memory:")

    try:
        yield conn, add_email(conn)
    finally:
        conn.close()


def acquire(conn, email_id, now=NOW, seconds=600):
    decision = acquire_reservation(
        conn, email_id,
        now=now, seconds=seconds,
    )

    assert decision.acquired
    assert decision.reason == "RESERVATION_ACQUIRED"
    assert decision.reservation is not None

    return decision.reservation


def test_acquire_pending_email(environment):
    conn, email_id = environment
    before = email_row(conn, email_id)

    reservation = acquire(conn, email_id)

    assert reservation.email_id == email_id
    assert reservation.token
    assert reservation.reserved_at == utc_timestamp(NOW)
    assert reservation.expires_at == utc_timestamp(later(600))

    assert email_row(conn, email_id) == before
    assert not conn.in_transaction

    row = reservation_row(conn, email_id)

    assert row["reservation_token"] == reservation.token
    assert row["expires_at"] == reservation.expires_at


def test_duplicate_acquisition_is_deferred(environment):
    conn, email_id = environment

    reservation = acquire(conn, email_id)
    before = reservation_row(conn, email_id)

    decision = acquire_reservation(
        conn, email_id, now=later(1)
    )

    assert not decision.acquired
    assert decision.reason == "ALREADY_RESERVED"
    assert decision.reservation is None
    assert decision.next_retry_at == reservation.expires_at
    assert reservation_row(conn, email_id) == before
    assert not conn.in_transaction


def test_unknown_email_is_rejected(environment):
    conn, email_id = environment

    decision = acquire_reservation(
        conn, email_id + 999, now=NOW
    )

    assert not decision.acquired
    assert decision.reason == "EMAIL_NOT_FOUND"
    assert not conn.in_transaction


@pytest.mark.parametrize("state, reason", [
    ("BLOCKED", "RECOVERY_BLOCKED"),
    ("REVIEW_REQUIRED", "MANUAL_REVIEW_REQUIRED"),
    ("UNKNOWN", "UNKNOWN_RECOVERY_STATE"),
])
def test_ineligible_state(environment, state, reason):
    conn, email_id = environment

    with conn:
        conn.execute(
            "UPDATE emails SET recovery_state=? WHERE id=?",
            (state, email_id),
        )

    before = email_row(conn, email_id)

    decision = acquire_reservation(
        conn, email_id, now=NOW
    )

    assert not decision.acquired
    assert decision.reason == reason
    assert reservation_row(conn, email_id) is None
    assert email_row(conn, email_id) == before


def test_completed_email_is_rejected(environment):
    conn, email_id = environment

    with conn:
        conn.execute(
            "UPDATE emails SET processed_at=?, "
            "recovery_state='COMPLETED' WHERE id=?",
            (utc_timestamp(NOW), email_id),
        )

    decision = acquire_reservation(
        conn, email_id, now=NOW
    )

    assert not decision.acquired
    assert decision.reason == "ALREADY_COMPLETED"
    assert reservation_row(conn, email_id) is None


def test_legacy_email_is_rejected(environment):
    conn, email_id = environment

    with conn:
        conn.execute(
            "UPDATE emails SET recovery_version=0 WHERE id=?",
            (email_id,),
        )

    decision = acquire_reservation(
        conn, email_id, now=NOW
    )

    assert not decision.acquired
    assert decision.reason == "LEGACY_METADATA_REQUIRED"


def test_failure_limit_is_enforced(environment):
    conn, email_id = environment

    with conn:
        conn.execute(
            "UPDATE emails SET attempt_count=3 WHERE id=?",
            (email_id,),
        )

    decision = acquire_reservation(
        conn, email_id, now=NOW
    )

    assert not decision.acquired
    assert decision.reason == "FAILURE_LIMIT_REACHED"


def test_retry_boundary(environment):
    conn, email_id = environment
    due = utc_timestamp(later(60))

    with conn:
        conn.execute(
            "UPDATE emails SET recovery_state='RETRY_WAIT', "
            "next_retry_at=? WHERE id=?",
            (due, email_id),
        )

    before = email_row(conn, email_id)

    decision = acquire_reservation(
        conn, email_id, now=later(59)
    )

    assert not decision.acquired
    assert decision.reason == "RETRY_NOT_DUE"
    assert decision.next_retry_at == due
    assert reservation_row(conn, email_id) is None

    acquire(conn, email_id, now=later(60))

    assert email_row(conn, email_id) == before


def test_expired_reservation_can_be_replaced(environment):
    conn, email_id = environment

    first = acquire(conn, email_id)

    denied = acquire_reservation(
        conn, email_id, now=later(599)
    )

    assert denied.reason == "ALREADY_RESERVED"

    second = acquire(conn, email_id, now=later(600))

    assert first.token != second.token
    assert second.expires_at == utc_timestamp(later(1200))

    assert reservation_row(
        conn, email_id
    )["reservation_token"] == second.token


def test_ownership_verification(environment):
    conn, email_id = environment
    reservation = acquire(conn, email_id)

    with conn:
        conn.execute("BEGIN IMMEDIATE")

        assert owns_reservation(
            conn, email_id, reservation.token, now=NOW
        )

        assert not owns_reservation(
            conn, email_id, "wrong-token", now=NOW
        )

        assert not owns_reservation(
            conn, email_id, reservation.token,
            now=later(600),
        )


def test_ownership_requires_transaction(environment):
    conn, email_id = environment
    reservation = acquire(conn, email_id)

    with pytest.raises(RuntimeError):
        owns_reservation(
            conn, email_id, reservation.token, now=NOW
        )


def test_renew_valid_reservation(environment):
    conn, email_id = environment
    reservation = acquire(conn, email_id)

    assert renew_reservation(
        conn, email_id, reservation.token,
        now=later(300),
    )

    row = reservation_row(conn, email_id)

    assert row["expires_at"] == utc_timestamp(later(900))
    assert row["reserved_at"] == reservation.reserved_at
    assert row["reservation_token"] == reservation.token


def test_renew_does_not_shorten_reservation(environment):
    conn, email_id = environment
    reservation = acquire(conn, email_id)

    assert renew_reservation(
        conn, email_id, reservation.token,
        seconds=10, now=later(1),
    )

    assert reservation_row(
        conn, email_id
    )["expires_at"] == reservation.expires_at


def test_expired_reservation_cannot_be_renewed(environment):
    conn, email_id = environment
    reservation = acquire(conn, email_id)
    before = reservation_row(conn, email_id)

    assert not renew_reservation(
        conn, email_id, reservation.token,
        now=later(600),
    )

    assert reservation_row(conn, email_id) == before


def test_stale_worker_cannot_modify_replacement(environment):
    conn, email_id = environment

    first = acquire(conn, email_id)
    second = acquire(conn, email_id, now=later(600))

    before = reservation_row(conn, email_id)

    assert not renew_reservation(
        conn, email_id, first.token,
        now=later(601),
    )

    assert not release_reservation(
        conn, email_id, first.token
    )

    with conn:
        conn.execute("BEGIN IMMEDIATE")

        assert not owns_reservation(
            conn, email_id, first.token,
            now=later(601),
        )

        assert owns_reservation(
            conn, email_id, second.token,
            now=later(601),
        )

    assert reservation_row(conn, email_id) == before


def test_release_matching_token(environment):
    conn, email_id = environment
    reservation = acquire(conn, email_id)

    assert not release_reservation(
        conn, email_id, "wrong-token"
    )

    assert release_reservation(
        conn, email_id, reservation.token
    )

    assert reservation_row(conn, email_id) is None

    assert not release_reservation(
        conn, email_id, reservation.token
    )

    replacement = acquire(conn, email_id)

    assert replacement.token != reservation.token


def test_transactional_release_rolls_back(environment):
    conn, email_id = environment
    reservation = acquire(conn, email_id)
    before = reservation_row(conn, email_id)

    with pytest.raises(RuntimeError):
        with conn:
            conn.execute("BEGIN IMMEDIATE")

            assert release_reservation_in_transaction(
                conn, email_id, reservation.token
            )

            assert reservation_row(conn, email_id) is None

            raise RuntimeError("Synthetic rollback")

    assert reservation_row(conn, email_id) == before


def test_transactional_release_commits(environment):
    conn, email_id = environment
    reservation = acquire(conn, email_id)

    with conn:
        conn.execute("BEGIN IMMEDIATE")

        assert release_reservation_in_transaction(
            conn, email_id, reservation.token
        )

    assert reservation_row(conn, email_id) is None


def test_transactional_release_requires_transaction(environment):
    conn, email_id = environment
    reservation = acquire(conn, email_id)

    with pytest.raises(RuntimeError):
        release_reservation_in_transaction(
            conn, email_id, reservation.token
        )


@pytest.mark.parametrize("seconds", [
    0, -1, True, 1.5, "600", None,
])
def test_invalid_duration(environment, seconds):
    conn, email_id = environment

    with pytest.raises(ValueError):
        acquire_reservation(
            conn, email_id, seconds=seconds, now=NOW
        )

    assert reservation_row(conn, email_id) is None
    assert not conn.in_transaction


def test_naive_clock_is_rejected(environment):
    conn, email_id = environment

    with pytest.raises(ValueError):
        acquire_reservation(
            conn, email_id,
            now=NOW.replace(tzinfo=None),
        )

    assert reservation_row(conn, email_id) is None
    assert not conn.in_transaction


def test_corrupt_reservation_fails_closed(environment):
    conn, email_id = environment
    reservation = acquire(conn, email_id)

    with conn:
        conn.execute(
            "UPDATE email_processing_reservations "
            "SET reserved_at='invalid-a', "
            "expires_at='invalid-z' WHERE email_id=?",
            (email_id,),
        )

    before = reservation_row(conn, email_id)

    decision = acquire_reservation(
        conn, email_id, now=later(9999)
    )

    assert not decision.acquired
    assert decision.reason == "INVALID_RESERVATION_RECORD"

    assert not renew_reservation(
        conn, email_id, reservation.token,
        now=NOW,
    )

    assert reservation_row(conn, email_id) == before


def test_active_transaction_is_not_committed(environment):
    conn, email_id = environment

    conn.execute("BEGIN IMMEDIATE")

    try:
        with pytest.raises(RuntimeError):
            acquire_reservation(
                conn, email_id, now=NOW
            )

        assert conn.in_transaction

    finally:
        conn.rollback()


def test_reservation_survives_database_reopening(tmp_path):
    path = tmp_path / "synthetic.db"

    conn = db.connect(str(path))

    try:
        email_id = add_email(conn)
        first = acquire(conn, email_id)
    finally:
        conn.close()

    conn = db.connect(str(path))

    try:
        denied = acquire_reservation(
            conn, email_id, now=later(1)
        )

        assert denied.reason == "ALREADY_RESERVED"

        second = acquire(
            conn, email_id, now=later(600)
        )

        assert second.token != first.token

        assert conn.execute(
            "PRAGMA integrity_check"
        ).fetchone()[0] == "ok"

    finally:
        conn.close()


def test_concurrent_acquisition_has_one_winner(tmp_path):
    path = tmp_path / "concurrent.db"

    conn = db.connect(str(path))

    try:
        email_id = add_email(conn)
    finally:
        conn.close()

    barrier = Barrier(2)

    def worker():
        connection = db.connect(
            str(path), initialize=False
        )

        try:
            barrier.wait(timeout=10)

            return acquire_reservation(
                connection, email_id, now=NOW
            )

        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(worker)
            for _ in range(2)
        ]

        results = [
            future.result(timeout=45)
            for future in futures
        ]

    winners = [r for r in results if r.acquired]
    denied = [r for r in results if not r.acquired]

    assert len(winners) == 1
    assert len(denied) == 1
    assert denied[0].reason == "ALREADY_RESERVED"

    conn = db.connect(str(path), initialize=False)

    try:
        assert reservation_row(
            conn, email_id
        )["reservation_token"] == winners[0].reservation.token

        assert conn.execute(
            "SELECT COUNT(*) FROM email_processing_reservations"
        ).fetchone()[0] == 1

        assert not conn.execute(
            "PRAGMA foreign_key_check"
        ).fetchall()

    finally:
        conn.close()
