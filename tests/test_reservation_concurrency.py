"""Concurrent reservation regression tests using isolated SQLite databases."""

import threading

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from mailtracker import db

from mailtracker.processing_reservations import (
    acquire_reservation,
    owns_reservation,
    release_reservation,
)


NOW = datetime(
    2026, 11, 27, 12, 0,
    tzinfo=timezone.utc,
)


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "reservation-concurrency.db"
    conn = db.connect(str(path))

    try:
        yield path, conn

    finally:
        conn.close()


def insert_email(conn, name):
    with conn:
        cursor = conn.execute(
            "INSERT INTO emails("
            "message_id, recovery_version, recovery_state"
            ") VALUES (?, 1, 'PENDING')",
            (f"<{name}@example.test>",),
        )

        return cursor.lastrowid


def email_snapshot(conn, email_id):
    row = conn.execute(
        "SELECT * FROM emails WHERE id=?",
        (email_id,),
    ).fetchone()

    assert row is not None

    return tuple(row)


def reservation_row(conn, email_id):
    return conn.execute(
        "SELECT * FROM email_processing_reservations "
        "WHERE email_id=?",
        (email_id,),
    ).fetchone()


def concurrent_acquire(path, email_ids, current):
    barrier = threading.Barrier(len(email_ids))

    def worker(email_id):
        conn = db.connect(
            str(path),
            initialize=False,
        )

        try:
            barrier.wait(timeout=30)

            decision = acquire_reservation(
                conn,
                email_id,
                now=current,
            )

            assert not conn.in_transaction

            return email_id, decision

        finally:
            conn.close()

    with ThreadPoolExecutor(
        max_workers=len(email_ids)
    ) as executor:

        futures = [
            executor.submit(worker, email_id)
            for email_id in email_ids
        ]

        return [
            future.result(timeout=60)
            for future in futures
        ]


def assert_single_owner(
    conn,
    email_id,
    decisions,
    expected_workers,
):
    assert len(decisions) == expected_workers

    winners = [
        decision
        for decision in decisions
        if decision.acquired
    ]

    losers = [
        decision
        for decision in decisions
        if not decision.acquired
    ]

    assert len(winners) == 1
    assert len(losers) == expected_workers - 1

    winner = winners[0].reservation

    assert winner is not None
    assert winner.email_id == email_id
    assert winner.token

    assert all(
        decision.reason == "ALREADY_RESERVED"
        for decision in losers
    )

    assert all(
        decision.reservation is None
        for decision in losers
    )

    assert all(
        decision.next_retry_at == winner.expires_at
        for decision in losers
    )

    stored = reservation_row(conn, email_id)

    assert stored is not None
    assert stored["reservation_token"] == winner.token
    assert stored["reserved_at"] == winner.reserved_at
    assert stored["expires_at"] == winner.expires_at

    return winner


def assert_clean_database(conn):
    assert not conn.in_transaction

    assert conn.execute(
        "SELECT COUNT(*) "
        "FROM email_processing_reservations"
    ).fetchone()[0] == 0

    assert conn.execute(
        "SELECT COUNT(*) FROM tasks"
    ).fetchone()[0] == 0

    assert conn.execute(
        "SELECT COUNT(*) FROM task_events"
    ).fetchone()[0] == 0

    assert conn.execute(
        "PRAGMA integrity_check"
    ).fetchone()[0] == "ok"

    assert conn.execute(
        "PRAGMA foreign_key_check"
    ).fetchall() == []


@pytest.mark.parametrize(
    "worker_count",
    [2, 4, 8, 16, 32],
)
@pytest.mark.parametrize(
    "round_number",
    [1, 2, 3],
)
def test_same_email_contention(
    database,
    worker_count,
    round_number,
):
    path, conn = database

    email_id = insert_email(
        conn,
        f"contention-{worker_count}-{round_number}",
    )

    before = email_snapshot(conn, email_id)

    results = concurrent_acquire(
        path,
        [email_id] * worker_count,
        NOW,
    )

    winner = assert_single_owner(
        conn,
        email_id,
        [decision for _, decision in results],
        worker_count,
    )

    assert email_snapshot(
        conn, email_id
    ) == before

    assert release_reservation(
        conn,
        email_id,
        winner.token,
    )

    assert reservation_row(
        conn, email_id
    ) is None

    assert email_snapshot(
        conn, email_id
    ) == before

    assert_clean_database(conn)


def test_independent_email_reservations(database):
    path, conn = database

    email_ids = [
        insert_email(
            conn,
            f"independent-{index}",
        )
        for index in range(16)
    ]

    snapshots = {
        email_id: email_snapshot(conn, email_id)
        for email_id in email_ids
    }

    results = concurrent_acquire(
        path,
        email_ids,
        NOW,
    )

    assert len(results) == 16

    tokens = set()

    for email_id, decision in results:
        assert decision.acquired

        reservation = decision.reservation

        assert reservation is not None
        assert reservation.email_id == email_id
        assert reservation.token not in tokens

        tokens.add(reservation.token)

        stored = reservation_row(conn, email_id)

        assert stored is not None

        assert stored["reservation_token"] == (
            reservation.token
        )

        assert email_snapshot(
            conn, email_id
        ) == snapshots[email_id]

    assert len(tokens) == 16

    assert conn.execute(
        "SELECT COUNT(*) "
        "FROM email_processing_reservations"
    ).fetchone()[0] == 16

    for email_id, decision in results:
        assert release_reservation(
            conn,
            email_id,
            decision.reservation.token,
        )

    for email_id in email_ids:
        assert email_snapshot(
            conn, email_id
        ) == snapshots[email_id]

    assert_clean_database(conn)


def test_expiration_replacement_contention(database):
    path, conn = database

    email_id = insert_email(
        conn,
        "expiration-contention",
    )

    before = email_snapshot(conn, email_id)

    original = acquire_reservation(
        conn,
        email_id,
        now=NOW,
    )

    assert original.acquired
    assert original.reservation is not None

    old_token = original.reservation.token

    expires = datetime.fromisoformat(
        original.reservation.expires_at
    )

    early = concurrent_acquire(
        path,
        [email_id] * 16,
        expires - timedelta(microseconds=1),
    )

    assert len(early) == 16

    assert all(
        not decision.acquired
        and decision.reason == "ALREADY_RESERVED"
        and decision.next_retry_at
        == original.reservation.expires_at
        for _, decision in early
    )

    assert reservation_row(
        conn, email_id
    )["reservation_token"] == old_token

    replacements = concurrent_acquire(
        path,
        [email_id] * 16,
        expires,
    )

    replacement = assert_single_owner(
        conn,
        email_id,
        [decision for _, decision in replacements],
        16,
    )

    assert replacement.token != old_token

    with conn:
        conn.execute("BEGIN IMMEDIATE")

        assert not owns_reservation(
            conn,
            email_id,
            old_token,
            now=expires,
        )

        assert owns_reservation(
            conn,
            email_id,
            replacement.token,
            now=expires,
        )

    assert not release_reservation(
        conn,
        email_id,
        old_token,
    )

    assert reservation_row(
        conn, email_id
    )["reservation_token"] == replacement.token

    assert email_snapshot(
        conn, email_id
    ) == before

    assert release_reservation(
        conn,
        email_id,
        replacement.token,
    )

    assert_clean_database(conn)


def test_mixed_email_contention(database):
    path, conn = database

    email_ids = [
        insert_email(
            conn,
            f"mixed-contention-{index}",
        )
        for index in range(4)
    ]

    snapshots = {
        email_id: email_snapshot(conn, email_id)
        for email_id in email_ids
    }

    # Eight workers compete for each of four emails.
    # Interleave groups to create mixed contention.

    requests = email_ids * 8

    assert len(requests) == 32

    results = concurrent_acquire(
        path,
        requests,
        NOW,
    )

    assert len(results) == 32

    winners = {}

    for email_id in email_ids:
        decisions = [
            decision
            for result_id, decision in results
            if result_id == email_id
        ]

        winners[email_id] = assert_single_owner(
            conn,
            email_id,
            decisions,
            8,
        )

        assert email_snapshot(
            conn, email_id
        ) == snapshots[email_id]

    assert len(winners) == 4

    assert len({
        reservation.token
        for reservation in winners.values()
    }) == 4

    assert conn.execute(
        "SELECT COUNT(*) "
        "FROM email_processing_reservations"
    ).fetchone()[0] == 4

    # An owner of one email must not be able to
    # release another email's reservation.

    for email_id, reservation in winners.items():
        for other_id in email_ids:
            if other_id != email_id:
                assert not release_reservation(
                    conn,
                    other_id,
                    reservation.token,
                )

    for email_id, reservation in winners.items():
        assert reservation_row(
            conn, email_id
        )["reservation_token"] == reservation.token

        assert release_reservation(
            conn,
            email_id,
            reservation.token,
        )

        assert email_snapshot(
            conn, email_id
        ) == snapshots[email_id]

    assert_clean_database(conn)
