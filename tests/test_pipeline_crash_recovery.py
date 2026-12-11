"""Pipeline crash recovery and stale-worker regression tests."""

from datetime import datetime, timezone

import pytest

from pathlib import Path

from mailtracker import db
from mailtracker import pipeline as pipeline_module
from mailtracker import processing_reservations
from mailtracker import recovery_policy

from mailtracker.pipeline import (
    Pipeline,
    ProcessingDeferredError,
)

from mailtracker.classifier import (
    Directory,
    RuleClassifier,
)

from mailtracker.config import (
    load_config,
    load_staff,
)

from mailtracker.email_recovery import reconstruct_email

from test_tracker import make


ROOT = Path(__file__).resolve().parents[1]


class SimulatedCrash(BaseException):
    pass


class Clock:
    def __init__(self):
        self.current = datetime(
            2026, 11, 27, 12, 0,
            tzinfo=timezone.utc,
        )

    def now(self):
        return self.current

    def advance_to(self, value):
        target = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        assert target >= self.current

        self.current = target


def reservation(conn, email_id):
    row = conn.execute(
        "SELECT * FROM email_processing_reservations "
        "WHERE email_id=?",
        (email_id,),
    ).fetchone()

    return dict(row) if row is not None else None


def snapshot(conn):
    return {
        table: [
            tuple(row)
            for row in conn.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            )
        ]
        for table in (
            "emails",
            "tasks",
            "task_events",
            "email_processing_reservations",
        )
    }


def count(conn, table):
    return conn.execute(
        f"SELECT COUNT(*) FROM {table}"
    ).fetchone()[0]


def reject_classification(mail):
    pytest.fail(
        "Ineligible email reached classification"
    )


def expect_deferred(callback, reason):
    with pytest.raises(ProcessingDeferredError) as exc:
        callback()

    assert exc.value.reason == reason

    return exc.value


def verify_completed(conn, email_id, worker, monkeypatch):
    row = conn.execute(
        "SELECT * FROM emails WHERE id=?",
        (email_id,),
    ).fetchone()

    assert row is not None
    assert row["recovery_state"] == "COMPLETED"
    assert row["processed_at"] is not None
    assert row["error"] is None
    assert row["error_code"] is None
    assert row["next_retry_at"] is None
    assert row["attempt_count"] == 0

    assert count(conn, "emails") == 1
    assert count(conn, "tasks") == 1
    assert count(conn, "task_events") == 1

    assert reservation(conn, email_id) is None
    assert not conn.in_transaction

    completed = snapshot(conn)

    with monkeypatch.context() as guard:
        guard.setattr(
            worker.classifier,
            "classify",
            reject_classification,
        )

        assert worker.process_stored_email(
            email_id
        ) == []

    assert snapshot(conn) == completed

    assert conn.execute(
        "PRAGMA integrity_check"
    ).fetchone()[0] == "ok"

    assert conn.execute(
        "PRAGMA foreign_key_check"
    ).fetchall() == []


@pytest.fixture
def workers(tmp_path, monkeypatch):
    clock = Clock()

    for module in (
        pipeline_module,
        processing_reservations,
        recovery_policy,
    ):
        monkeypatch.setattr(
            module,
            "utc_now",
            clock.now,
        )

    cfg = load_config(
        ROOT / "config.example.yaml"
    )

    cfg["database"] = str(
        tmp_path / "retry.db"
    )

    cfg["mail_source"] = "graph_mailboxes"
    cfg["graph"]["sync_out_of_office"] = False

    staff = load_staff(
        ROOT / "staff.example.yaml"
    )

    directory = Directory(staff)

    conn_a = None
    conn_b = None

    try:
        conn_a = db.connect(cfg["database"])

        db.sync_staff(conn_a, staff)

        conn_b = db.connect(
            cfg["database"],
            initialize=False,
        )

        worker_a = Pipeline(
            conn_a,
            cfg,
            directory,
            RuleClassifier(directory),
        )

        worker_b = Pipeline(
            conn_b,
            cfg,
            directory,
            RuleClassifier(directory),
        )

        raw = make(
            "client@c.com",
            "sipho@avemel.com",
            "Invoice",
            "Please send the invoice.",
            headers={
                "Message-ID": "<crash-regression@c>"
            },
        )

        email_id = worker_a.store_raw(raw)

        initial = snapshot(conn_a)

        assert count(conn_a, "emails") == 1
        assert count(conn_a, "tasks") == 0
        assert count(conn_a, "task_events") == 0

        assert reservation(
            conn_a, email_id
        ) is None

        stored = conn_a.execute(
            "SELECT * FROM emails WHERE id=?",
            (email_id,),
        ).fetchone()

        classification = worker_a.classifier.classify(
            reconstruct_email(stored)
        )

        assert classification.actionable
        assert len(classification.tasks) == 1
        assert snapshot(conn_a) == initial

        yield (
            clock,
            conn_a,
            conn_b,
            worker_a,
            worker_b,
            email_id,
            initial,
        )

    finally:
        if conn_a is not None:
            conn_a.close()

        if conn_b is not None:
            conn_b.close()


def test_crash_recovery_after_reservation_expiry(
    workers,
    monkeypatch,
):
    (
        clock,
        conn_a,
        conn_b,
        worker_a,
        worker_b,
        email_id,
        initial,
    ) = workers

    def crash(mail):
        raise SimulatedCrash()

    with monkeypatch.context() as guard:
        guard.setattr(
            worker_a.classifier,
            "classify",
            crash,
        )

        with pytest.raises(SimulatedCrash):
            worker_a.process_stored_email(
                email_id
            )

    lease = reservation(conn_b, email_id)

    assert lease is not None

    assert count(conn_b, "tasks") == 0
    assert count(conn_b, "task_events") == 0

    assert snapshot(conn_b)["emails"] == (
        initial["emails"]
    )

    conn_a.close()

    reserved_snapshot = snapshot(conn_b)

    with monkeypatch.context() as guard:
        guard.setattr(
            worker_b.classifier,
            "classify",
            reject_classification,
        )

        deferred = expect_deferred(
            lambda: worker_b.process_stored_email(
                email_id
            ),
            "ALREADY_RESERVED",
        )

    assert deferred.next_retry_at == (
        lease["expires_at"]
    )

    assert snapshot(conn_b) == reserved_snapshot

    clock.advance_to(lease["expires_at"])

    assert len(
        worker_b.process_stored_email(email_id)
    ) == 1

    verify_completed(
        conn_b,
        email_id,
        worker_b,
        monkeypatch,
    )


@pytest.mark.parametrize(
    "outcome",
    ["success", "failure"],
)
def test_stale_worker_cannot_overwrite_replacement(
    workers,
    monkeypatch,
    outcome,
):
    (
        clock,
        conn_a,
        conn_b,
        worker_a,
        worker_b,
        email_id,
        initial,
    ) = workers

    original_classify = worker_a.classifier.classify

    replacement = {}

    def interrupted_classification(mail):
        lease = reservation(conn_b, email_id)

        assert lease is not None

        clock.advance_to(lease["expires_at"])

        assert len(
            worker_b.process_stored_email(
                email_id
            )
        ) == 1

        replacement["snapshot"] = snapshot(conn_b)

        if outcome == "failure":
            raise RuntimeError(
                "Simulated stale classifier failure"
            )

        return original_classify(mail)

    with monkeypatch.context() as guard:
        guard.setattr(
            worker_a.classifier,
            "classify",
            interrupted_classification,
        )

        expect_deferred(
            lambda: worker_a.process_stored_email(
                email_id
            ),
            "RESERVATION_LOST",
        )

    assert "snapshot" in replacement

    assert snapshot(conn_b) == (
        replacement["snapshot"]
    )

    assert not conn_a.in_transaction

    verify_completed(
        conn_b,
        email_id,
        worker_b,
        monkeypatch,
    )


def test_transaction_expiry_rolls_back_task_and_audit(
    workers,
    monkeypatch,
):
    (
        clock,
        conn_a,
        conn_b,
        worker_a,
        worker_b,
        email_id,
        initial,
    ) = workers

    original_create = worker_a._create_task

    observed = {
        "task_created": False,
        "audit_created": False,
    }

    def expire_after_create(*args, **kwargs):
        task_id = original_create(
            *args, **kwargs
        )

        assert conn_a.in_transaction

        assert count(conn_a, "tasks") == 1
        observed["task_created"] = True

        assert count(conn_a, "task_events") == 1
        observed["audit_created"] = True

        lease = reservation(conn_a, email_id)

        assert lease is not None

        clock.advance_to(lease["expires_at"])

        return task_id

    with monkeypatch.context() as guard:
        guard.setattr(
            worker_a,
            "_create_task",
            expire_after_create,
        )

        expect_deferred(
            lambda: worker_a.process_stored_email(
                email_id
            ),
            "RESERVATION_LOST",
        )

    assert observed["task_created"]
    assert observed["audit_created"]

    assert not conn_a.in_transaction

    assert count(conn_b, "tasks") == 0
    assert count(conn_b, "task_events") == 0

    assert snapshot(conn_b)["emails"] == (
        initial["emails"]
    )

    assert reservation(conn_b, email_id) is not None

    assert len(
        worker_b.process_stored_email(email_id)
    ) == 1

    verify_completed(
        conn_b,
        email_id,
        worker_b,
        monkeypatch,
    )
