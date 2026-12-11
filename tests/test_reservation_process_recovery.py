"""Windows-spawn integration tests for process-level reservation recovery."""

from __future__ import annotations

import multiprocessing
import os
import re
import socket
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from mailtracker import db
from mailtracker.classifier import Classification, Directory, RuleClassifier, TaskDraft
from mailtracker.config import load_config, load_staff
from mailtracker.processing_reservations import acquire_reservation, release_reservation
from mailtracker.pipeline import Pipeline, ProcessingDeferredError

from test_tracker import make


ROOT = Path(__file__).resolve().parents[1]
BASE_TIME = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
RENEWAL_ADVANCE_SECONDS = 120
CHILD_TIMEOUT_SECONDS = 20


def _blocked_network(*_args, **_kwargs):
    raise RuntimeError("network access blocked in process-recovery test")


def _clear_credentials():
    pattern = re.compile(r"(?i)(secret|password|token|api.?key|credential)")
    for name in list(os.environ):
        if pattern.search(name):
            os.environ.pop(name, None)


def _apply_safety_guards():
    _clear_credentials()
    socket.socket.connect = _blocked_network
    socket.socket.connect_ex = _blocked_network
    socket.create_connection = _blocked_network


@pytest.fixture(autouse=True)
def parent_safety_guards(monkeypatch):
    _clear_credentials()
    monkeypatch.setattr(socket.socket, "connect", _blocked_network)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked_network)
    monkeypatch.setattr(socket, "create_connection", _blocked_network)


def _controlled_now(shared_clock):
    with shared_clock.get_lock():
        seconds = shared_clock.value
    return BASE_TIME + timedelta(seconds=seconds)


def _set_clock(shared_clock, seconds):
    with shared_clock.get_lock():
        shared_clock.value = float(seconds)


def _clock_at(timestamp):
    parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    return (parsed - BASE_TIME).total_seconds()


class _IPCClassifier:
    def __init__(self, status_pipe, control_pipe, *, block, outcome):
        self.status_pipe = status_pipe
        self.control_pipe = control_pipe
        self.block = block
        self.outcome = outcome
        self.calls = 0

    def classify(self, _mail):
        self.calls += 1
        self.status_pipe.send(("classifying", self.calls))
        if self.block:
            if not self.control_pipe.poll(CHILD_TIMEOUT_SECONDS):
                raise TimeoutError("parent did not release synthetic classifier")
            if self.control_pipe.recv() != "resume":
                raise RuntimeError("unexpected synthetic classifier control")
        if self.outcome == "failure":
            raise RuntimeError("synthetic classifier failure")
        return Classification(
            True,
            "synthetic process-recovery result",
            tasks=[TaskDraft(
                title="Reconcile synthetic invoice",
                assignee="sipho@avemel.com",
                description="Reconcile the synthetic invoice.",
                estimated_hours=1,
            )],
            engine="synthetic",
        )


def _process_worker(
    database_path,
    email_id,
    shared_clock,
    status_pipe,
    renewal_pipe,
    control_pipe,
    *,
    block_classifier,
    classifier_outcome,
    advance_clock_on_renewal,
):
    """Spawn target: use the actual Pipeline and ReservationRenewal paths."""
    _apply_safety_guards()

    from mailtracker import pipeline as pipeline_module
    from mailtracker import processing_reservations, recovery_eligibility, recovery_policy
    from mailtracker import reservation_renewal as renewal_module
    from mailtracker.classifier import Directory, RuleClassifier
    from mailtracker.config import load_config, load_staff
    from mailtracker.db import connect
    from mailtracker.pipeline import Pipeline, ProcessingDeferredError
    from mailtracker.reservation_renewal import ReservationRenewal

    connection = None
    try:
        now = lambda: _controlled_now(shared_clock)
        for module in (
            processing_reservations,
            recovery_eligibility,
            recovery_policy,
            pipeline_module,
        ):
            module.utc_now = now

        original_acquire = pipeline_module.acquire_reservation

        def report_acquisition(conn, target_id, *args, **kwargs):
            decision = original_acquire(conn, target_id, *args, **kwargs)
            if decision.acquired and decision.reservation is not None:
                status_pipe.send((
                    "acquired",
                    decision.reservation.token,
                    decision.reservation.expires_at,
                ))
            return decision

        pipeline_module.acquire_reservation = report_acquisition

        original_renew = renewal_module.renew_reservation
        first_clock_advance = __import__("threading").Event()
        reported_success = __import__("threading").Event()
        reported_loss = __import__("threading").Event()

        def report_renewal(conn, target_id, token, **kwargs):
            if advance_clock_on_renewal and not first_clock_advance.is_set():
                with shared_clock.get_lock():
                    shared_clock.value += RENEWAL_ADVANCE_SECONDS
                first_clock_advance.set()
            result = original_renew(conn, target_id, token, **kwargs)
            if result and not reported_success.is_set():
                reported_success.set()
                row = conn.execute(
                    "SELECT reservation_token, expires_at "
                    "FROM email_processing_reservations WHERE email_id=?",
                    (target_id,),
                ).fetchone()
                renewal_pipe.send(("renewed", row["reservation_token"], row["expires_at"]))
            elif not result and not reported_loss.is_set():
                reported_loss.set()
                renewal_pipe.send(("lost", token))
            return result

        renewal_module.renew_reservation = report_renewal

        cfg = load_config(ROOT / "config.example.yaml")
        cfg["database"] = database_path
        cfg["mail_source"] = "graph_mailboxes"
        cfg["routing"]["mode"] = "direct"
        cfg["graph"]["sync_out_of_office"] = False
        staff = load_staff(ROOT / "staff.example.yaml")
        directory = Directory(staff)
        connection = connect(database_path, initialize=False)
        pipeline = Pipeline(connection, cfg, directory, RuleClassifier(directory))
        pipeline.classifier = _IPCClassifier(
            status_pipe,
            control_pipe,
            block=block_classifier,
            outcome=classifier_outcome,
        )

        def renewal_factory(origin, target_id, token):
            return ReservationRenewal(
                origin,
                target_id,
                token,
                interval_seconds=0.02,
                max_lifetime_seconds=600,
            )

        pipeline_module.ReservationRenewal = renewal_factory
        try:
            created = pipeline.process_stored_email(email_id)
            status_pipe.send(("completed", created, pipeline.classifier.calls))
        except ProcessingDeferredError as exc:
            status_pipe.send(("deferred", exc.reason, pipeline.classifier.calls))
    finally:
        if connection is not None:
            connection.close()
        for pipe in (status_pipe, renewal_pipe, control_pipe):
            try:
                pipe.close()
            except OSError:
                pass


def _start_worker(ctx, database_path, email_id, shared_clock, *, block, outcome, advance):
    status_recv, status_send = ctx.Pipe(duplex=False)
    renewal_recv, renewal_send = ctx.Pipe(duplex=False)
    control_recv, control_send = ctx.Pipe(duplex=False)
    process = ctx.Process(
        target=_process_worker,
        args=(
            database_path,
            email_id,
            shared_clock,
            status_send,
            renewal_send,
            control_recv,
        ),
        kwargs={
            "block_classifier": block,
            "classifier_outcome": outcome,
            "advance_clock_on_renewal": advance,
        },
        name="test-reservation-worker",
    )
    try:
        process.start()
    except BaseException:
        for pipe in (status_recv, status_send, renewal_recv, renewal_send, control_recv, control_send):
            pipe.close()
        raise
    status_send.close()
    renewal_send.close()
    control_recv.close()
    return {
        "process": process,
        "status": status_recv,
        "renewal": renewal_recv,
        "control": control_send,
    }


def _receive(pipe, expected, timeout=CHILD_TIMEOUT_SECONDS):
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not pipe.poll(remaining):
            raise AssertionError(f"timed out waiting for IPC message {expected!r}")
        message = pipe.recv()
        if message[0] == expected:
            return message


def _release_child(handle, *, terminate=False):
    process = handle["process"]
    if process.is_alive() and terminate:
        process.terminate()
    if process.is_alive():
        process.join(CHILD_TIMEOUT_SECONDS)
    if process.is_alive():
        # This is only the specific process object created by this test.
        process.terminate()
        process.join(CHILD_TIMEOUT_SECONDS)
    for key in ("status", "renewal", "control"):
        try:
            handle[key].close()
        except OSError:
            pass
    if not process.is_alive():
        process.close()


def _seed_database(path):
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["database"] = str(path)
    cfg["mail_source"] = "graph_mailboxes"
    cfg["routing"]["mode"] = "direct"
    cfg["graph"]["sync_out_of_office"] = False
    staff = load_staff(ROOT / "staff.example.yaml")
    directory = Directory(staff)
    connection = db.connect(str(path))
    db.sync_staff(connection, staff)
    pipeline = Pipeline(connection, cfg, directory, RuleClassifier(directory))
    raw = make(
        "client@c.com",
        "sipho@avemel.com",
        "Please reconcile the synthetic invoice",
        "Please reconcile the synthetic invoice for the isolated process recovery test.",
        headers={"Message-ID": "<process-recovery@example.test>"},
    )
    email_id = pipeline.store_raw(raw)
    return connection, email_id


def _reservation(connection, email_id):
    return connection.execute(
        "SELECT * FROM email_processing_reservations WHERE email_id=?",
        (email_id,),
    ).fetchone()


def _assert_integrity(connection):
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def _complete_counts(connection, email_id):
    email = connection.execute(
        "SELECT processed_at, recovery_state, error FROM emails WHERE id=?",
        (email_id,),
    ).fetchone()
    assert email["processed_at"] is not None
    assert email["recovery_state"] == "COMPLETED"
    assert email["error"] is None
    assert connection.execute(
        "SELECT COUNT(*) FROM tasks WHERE email_id=?", (email_id,)
    ).fetchone()[0] == 1
    assert connection.execute(
        "SELECT COUNT(*) FROM task_events e JOIN tasks t ON t.id=e.task_id "
        "WHERE t.email_id=?", (email_id,),
    ).fetchone()[0] == 1
    assert _reservation(connection, email_id) is None


def test_killed_process_recovers_only_at_exact_expiry(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    shared_clock = ctx.Value("d", 0.0)
    database_path = tmp_path / "killed-process.db"
    parent_connection, email_id = _seed_database(database_path)
    child = None
    replacement = None
    try:
        child = _start_worker(
            ctx, str(database_path), email_id, shared_clock,
            block=True, outcome="success", advance=True,
        )
        acquired = _receive(child["status"], "acquired")
        original_token = acquired[1]
        original_expiry = acquired[2]
        _receive(child["status"], "classifying")

        renewed = _receive(child["renewal"], "renewed")
        assert renewed[1] == original_token
        assert renewed[2] > original_expiry
        persisted = _reservation(parent_connection, email_id)
        assert persisted["reservation_token"] == original_token
        assert persisted["expires_at"] == renewed[2]

        now = _controlled_now(shared_clock)
        denied = acquire_reservation(parent_connection, email_id, now=now)
        assert not denied.acquired
        assert denied.reason == "ALREADY_RESERVED"

        # Actual process termination occurs before the fake clock advances.
        process = child["process"]
        process.terminate()
        process.join(CHILD_TIMEOUT_SECONDS)
        assert not process.is_alive()
        assert process.exitcode is not None
        dead_expiry = _reservation(parent_connection, email_id)["expires_at"]
        assert _reservation(parent_connection, email_id)["expires_at"] == dead_expiry
        denied_again = acquire_reservation(
            parent_connection,
            email_id,
            now=_controlled_now(shared_clock),
        )
        assert not denied_again.acquired
        assert denied_again.reason == "ALREADY_RESERVED"

        exact_expiry_seconds = _clock_at(dead_expiry)
        _set_clock(shared_clock, exact_expiry_seconds)
        assert _controlled_now(shared_clock).isoformat() == datetime.fromisoformat(
            dead_expiry.replace("Z", "+00:00")
        ).isoformat()

        replacement = _start_worker(
            ctx, str(database_path), email_id, shared_clock,
            block=False, outcome="success", advance=False,
        )
        replacement_acquired = _receive(replacement["status"], "acquired")
        assert replacement_acquired[1] != original_token
        result = _receive(replacement["status"], "completed")
        assert result[2] == 1
        replacement["process"].join(CHILD_TIMEOUT_SECONDS)
        assert not replacement["process"].is_alive()
        assert replacement["process"].exitcode == 0

        _complete_counts(parent_connection, email_id)
        forbidden = type("NoReclassify", (), {
            "calls": 0,
            "classify": lambda self, _mail: (_ for _ in ()).throw(
                AssertionError("completed synthetic email was reclassified")
            ),
        })()
        cfg = load_config(ROOT / "config.example.yaml")
        cfg["database"] = str(database_path)
        staff = load_staff(ROOT / "staff.example.yaml")
        pipeline = Pipeline(parent_connection, cfg, Directory(staff), forbidden)
        assert pipeline.process_stored_email(email_id) == []
        assert forbidden.calls == 0
        _assert_integrity(parent_connection)
    finally:
        if child is not None:
            _release_child(child, terminate=True)
        if replacement is not None:
            _release_child(replacement, terminate=True)
        parent_connection.close()
        del shared_clock


@pytest.mark.parametrize("stale_outcome", ["success", "failure"])
def test_active_stale_worker_cannot_change_replacement(
    tmp_path, stale_outcome
):
    ctx = multiprocessing.get_context("spawn")
    shared_clock = ctx.Value("d", 0.0)
    database_path = tmp_path / f"stale-{stale_outcome}.db"
    parent_connection, email_id = _seed_database(database_path)
    stale = None
    replacement = None
    try:
        stale = _start_worker(
            ctx, str(database_path), email_id, shared_clock,
            block=True, outcome=stale_outcome, advance=False,
        )
        original_acquisition = _receive(stale["status"], "acquired")
        original_token = original_acquisition[1]
        _receive(stale["status"], "classifying")
        renewed = _receive(stale["renewal"], "renewed")
        assert renewed[1] == original_token

        original_lease = _reservation(parent_connection, email_id)
        assert original_lease["reservation_token"] == original_token
        _set_clock(shared_clock, _clock_at(original_lease["expires_at"]))

        replacement = _start_worker(
            ctx, str(database_path), email_id, shared_clock,
            block=True, outcome="success", advance=False,
        )
        replacement_acquisition = _receive(replacement["status"], "acquired")
        _receive(replacement["status"], "classifying")
        replacement_token = replacement_acquisition[1]
        assert replacement_token != original_token
        row = _reservation(parent_connection, email_id)
        assert row["reservation_token"] == replacement_token

        stale_loss = _receive(stale["renewal"], "lost")
        assert stale_loss[1] == original_token
        before_stale_resume = tuple(_reservation(parent_connection, email_id))
        assert not release_reservation(parent_connection, email_id, original_token)
        assert tuple(_reservation(parent_connection, email_id)) == before_stale_resume

        stale["control"].send("resume")
        deferred = _receive(stale["status"], "deferred")
        assert deferred[1] == "RESERVATION_LOST"
        assert deferred[2] == 1
        stale["process"].join(CHILD_TIMEOUT_SECONDS)
        assert not stale["process"].is_alive()
        assert stale["process"].exitcode == 0
        assert tuple(_reservation(parent_connection, email_id)) == before_stale_resume
        email = parent_connection.execute(
            "SELECT processed_at, error, attempt_count FROM emails WHERE id=?",
            (email_id,),
        ).fetchone()
        assert tuple(email) == (None, None, 0)
        assert parent_connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        assert parent_connection.execute("SELECT COUNT(*) FROM task_events").fetchone()[0] == 0

        replacement["control"].send("resume")
        result = _receive(replacement["status"], "completed")
        assert result[2] == 1
        replacement["process"].join(CHILD_TIMEOUT_SECONDS)
        assert not replacement["process"].is_alive()
        assert replacement["process"].exitcode == 0
        _complete_counts(parent_connection, email_id)
        _assert_integrity(parent_connection)
    finally:
        if stale is not None:
            _release_child(stale, terminate=True)
        if replacement is not None:
            _release_child(replacement, terminate=True)
        parent_connection.close()
        del shared_clock
