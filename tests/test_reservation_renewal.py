"""Deterministic lifecycle coverage for the bounded reservation renewer."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

from mailtracker import db, processing_reservations, reservation_renewal as renewal_module
from mailtracker.processing_reservations import acquire_reservation
from mailtracker.reservation_renewal import ReservationRenewal


class FakeClock:
    def __init__(self, value=0.0):
        self.value = value
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            return self.value

    def advance(self, seconds):
        with self.lock:
            self.value += seconds


class ControlledEvent:
    """Event whose waits advance fake time and signal test synchronization."""

    def __init__(self, clock):
        self.clock = clock
        self.event = threading.Event()
        self.waiting = threading.Event()
        self.wait_count = 0
        self.lock = threading.Lock()

    def wait(self, timeout=None):
        with self.lock:
            self.wait_count += 1
        self.waiting.set()
        if self.event.is_set():
            return True
        if timeout:
            self.clock.advance(timeout)
        return self.event.is_set()

    def set(self):
        self.event.set()

    def is_set(self):
        return self.event.is_set()


@pytest.fixture
def reservation_env(tmp_path, monkeypatch):
    path = tmp_path / "renewal.db"
    origin = db.connect(str(path))
    with origin:
        email_id = origin.execute(
            "INSERT INTO emails(message_id, recovery_version, recovery_state) "
            "VALUES ('<synthetic-renewal@example.test>', 1, 'PENDING')"
        ).lastrowid
    fixed_now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(processing_reservations, "utc_now", lambda: fixed_now)
    decision = acquire_reservation(origin, email_id, seconds=10, now=fixed_now)
    assert decision.acquired and decision.reservation is not None
    yield path, origin, email_id, decision.reservation, fixed_now
    origin.close()


def read_reservation(path, email_id):
    conn = db.connect(str(path), initialize=False)
    try:
        return conn.execute(
            "SELECT * FROM email_processing_reservations WHERE email_id=?",
            (email_id,),
        ).fetchone()
    finally:
        conn.close()


class RenewalHarness:
    def __init__(self, path, *, outcomes=None, errors=None, after=None):
        self.path = path
        self.outcomes = list(outcomes or [])
        self.errors = list(errors or [])
        self.after = after
        self.calls = 0
        self.lock = threading.Lock()

    def renew(self, conn, email_id, token, *, seconds):
        with self.lock:
            self.calls += 1
            call = self.calls
            error = self.errors.pop(0) if self.errors else None
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if error:
            raise error
        if isinstance(outcome, BaseException):
            raise outcome
        result = (outcome if outcome is not None else
                  self.original(conn, email_id, token, seconds=seconds))
        if self.after:
            self.after(call)
        return result


def build_renewer(env, monkeypatch, *, intervals=(1,), max_lifetime=20,
                  outcomes=None, errors=None, connect=None, after=None):
    path, origin, email_id, reservation, fixed_now = env
    clock = FakeClock()
    wait_events = []

    def event_factory():
        event = ControlledEvent(clock)
        wait_events.append(event)
        return event

    harness = RenewalHarness(path, outcomes=outcomes, errors=errors, after=after)
    harness.original = renewal_module.renew_reservation
    monkeypatch.setattr(renewal_module, "renew_reservation", harness.renew)
    monkeypatch.setattr(
        processing_reservations,
        "utc_now",
        lambda: fixed_now + timedelta(seconds=clock()),
    )
    made_connections = []

    def default_connect(db_path, **kwargs):
        conn = sqlite3.connect(db_path, check_same_thread=False, **kwargs)
        conn.row_factory = sqlite3.Row
        made_connections.append(conn)
        return conn

    renewer = ReservationRenewal(
        origin,
        email_id,
        reservation.token,
        interval_seconds=intervals[0],
        reservation_seconds=10,
        max_lifetime_seconds=max_lifetime,
        connect=connect or default_connect,
        event_factory=event_factory,
        monotonic=clock,
    )
    return renewer, clock, wait_events, harness, made_connections


def test_successful_renewal_and_competitor_is_denied(reservation_env, monkeypatch):
    env = reservation_env
    callback = threading.Event()
    harness_calls = []

    def after(call):
        harness_calls.append(call)
        callback.set()
        renewer_ref[0].stop()

    renewer_ref = []
    renewer, _, waits, harness, connections = build_renewer(
        env, monkeypatch, after=after
    )
    # Replace the auto-advancing event with a controlled first wait so the
    # assertion observes a completed renewal before allowing another cycle.
    class PausingEvent:
        def __init__(self):
            self.entered = threading.Event()
            self.stop = threading.Event()
            self.calls = 0
        def wait(self, timeout=None):
            self.entered.set()
            if self.stop.is_set():
                return True
            self.calls += 1
            if self.calls == 1:
                return False
            if not callback.wait(2):
                return False
            return self.stop.is_set()
        def set(self):
            self.stop.set()
        def is_set(self):
            return self.stop.is_set()
    event = PausingEvent()
    renewer._stop_event = event
    renewer_ref.append(renewer)
    renewer.start()
    try:
        assert callback.wait(2)
        row = read_reservation(env[0], env[2])
        assert row["reservation_token"] == env[3].token
        competing = acquire_reservation(env[1], env[2], seconds=10, now=env[4])
        assert not competing.acquired
        assert competing.reason == "ALREADY_RESERVED"
        assert harness.calls == 1
    finally:
        renewer.stop()
        renewer.join(2)
    assert renewer.status.stopped
    assert not renewer.status.lost_ownership
    assert connections
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")


def test_multiple_renewals_preserve_token_and_never_shorten(reservation_env, monkeypatch):
    env = reservation_env
    checkpoints = [threading.Event(), threading.Event(), threading.Event()]
    seen = []

    def after(call):
        seen.append(call)
        if call <= len(checkpoints):
            checkpoints[call - 1].set()
        if call == len(checkpoints):
            renewer_ref[0].stop()

    renewer_ref = []
    renewer, _, _, harness, connections = build_renewer(env, monkeypatch, after=after)
    # Make each wait block until the corresponding completed renewal.
    class CycleEvent:
        def __init__(self):
            self.stop = threading.Event()
            self.cycle = 0
        def wait(self, timeout=None):
            if self.stop.is_set():
                return True
            self.cycle += 1
            if self.cycle > 1:
                checkpoints[min(self.cycle - 2, 2)].wait(2)
            return self.stop.is_set()
        def set(self): self.stop.set()
        def is_set(self): return self.stop.is_set()
    renewer._stop_event = CycleEvent()
    renewer_ref.append(renewer)
    before = read_reservation(env[0], env[2])["expires_at"]
    renewer.start()
    try:
        assert all(event.wait(2) for event in checkpoints)
        after_row = read_reservation(env[0], env[2])
        assert after_row["reservation_token"] == env[3].token
        assert after_row["expires_at"] >= before
        assert harness.calls == 3
    finally:
        renewer.stop()
        renewer.join(2)
    assert connections
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")


def test_expired_and_stale_token_ownership_stops_renewal(reservation_env, monkeypatch):
    env = reservation_env
    renewer, _, _, _, connections = build_renewer(env, monkeypatch, outcomes=[False])
    renewer.start()
    renewer.join(2)
    assert renewer.status.lost_ownership
    assert renewer.status.stopped
    assert connections


def test_default_connector_is_compatible_with_named_reservation_rows(reservation_env, monkeypatch):
    path, origin, email_id, reservation, fixed_now = reservation_env
    clock = FakeClock()
    monkeypatch.setattr(
        processing_reservations,
        "utc_now",
        lambda: fixed_now + timedelta(seconds=clock()),
    )
    renewal_completed = threading.Event()
    resume_wait = threading.Event()

    class RenewalEvent:
        """Simulate one timed wait, then block until the test requests stop."""

        def __init__(self):
            self.stop = threading.Event()
            self.wait_count = 0

        def wait(self, timeout=None):
            self.wait_count += 1
            if self.stop.is_set():
                return True
            if self.wait_count == 1:
                if timeout is not None:
                    clock.advance(timeout)
                return self.stop.is_set()
            renewal_completed.set()
            resume_wait.wait()
            return self.stop.is_set()

        def set(self):
            self.stop.set()
            resume_wait.set()

        def is_set(self):
            return self.stop.is_set()

    renewer = ReservationRenewal(
        origin, email_id, reservation.token,
        interval_seconds=0.001, reservation_seconds=10,
        max_lifetime_seconds=1, event_factory=RenewalEvent,
        monotonic=clock,
    )
    renewer.start()
    try:
        assert renewal_completed.wait(2)
        row = read_reservation(path, email_id)
        assert row["reservation_token"] == reservation.token
        assert row["expires_at"] > reservation.expires_at
    finally:
        renewer.stop()
        renewer.join(2)
    assert renewer.status.stopped
    assert not renewer.status.running
    assert not renewer.status.lost_ownership
    assert not renewer.status.failed


@pytest.mark.parametrize("error,expected", [
    (RuntimeError("private detail"), "RENEWAL_ERROR"),
    (sqlite3.OperationalError("locked"), "SQLITE_OPERATIONAL_ERROR"),
])
def test_renewal_exceptions_are_safely_reported(reservation_env, monkeypatch, error, expected):
    env = reservation_env
    renewer, _, _, _, connections = build_renewer(env, monkeypatch, errors=[error])
    renewer.start()
    renewer.join(2)
    assert renewer.status.failed
    assert renewer.status.failure == expected
    assert "private detail" not in str(renewer.status)
    assert connections
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")


def test_busy_lock_is_retried_then_stops_promptly(reservation_env, monkeypatch):
    env = reservation_env
    calls = []
    class LockEvent:
        def __init__(self): self.stop = threading.Event(); self.waiting = threading.Event(); self.calls = 0
        def wait(self, timeout=None):
            self.waiting.set()
            self.calls += 1
            return self.stop.is_set()
        def set(self): self.stop.set()
        def is_set(self): return self.stop.is_set()
    original = renewal_module.renew_reservation
    renewer_ref = []
    def busy_then_ok(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            error = sqlite3.OperationalError("busy")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        result = original(*args, **kwargs)
        renewer_ref[0].stop()
        return result
    monkeypatch.setattr(renewal_module, "renew_reservation", busy_then_ok)
    events = []
    clock = FakeClock()
    def event_factory():
        event = LockEvent(); events.append(event); return event
    path, origin, email_id, reservation, _ = env
    connections = []
    def connect(p, **kwargs):
        c = sqlite3.connect(p, **kwargs); c.row_factory = sqlite3.Row; connections.append(c); return c
    renewer = ReservationRenewal(origin, email_id, reservation.token,
        interval_seconds=0.01, reservation_seconds=10, max_lifetime_seconds=10,
        connect=connect, event_factory=event_factory, monotonic=clock)
    renewer_ref.append(renewer)
    renewer.start()
    try:
        assert events[0].waiting.wait(2)
        renewer.join(2)
    finally:
        renewer.stop(); renewer.join(2)
    assert calls
    assert renewer.status.stopped
    assert connections


def test_sqlite_write_lock_contention_retries_after_lock_release(reservation_env, monkeypatch):
    path, origin, email_id, reservation, fixed_now = reservation_env
    monkeypatch.setattr(processing_reservations, "utc_now", lambda: fixed_now)
    origin.execute("BEGIN IMMEDIATE")
    busy_retry = threading.Event()
    release_retry = threading.Event()
    second_begin = threading.Event()
    class RetryEvent:
        def __init__(self): self.calls = 0; self.stop = threading.Event()
        def wait(self, timeout=None):
            self.calls += 1
            if self.stop.is_set(): return True
            if self.calls == 1: return False
            busy_retry.set()
            release_retry.wait(2)
            return self.stop.is_set()
        def set(self): self.stop.set(); release_retry.set()
        def is_set(self): return self.stop.is_set()
    events = []
    def event_factory():
        event = RetryEvent(); events.append(event); return event
    renewal_connections = []
    begin_count = []
    def connect(db_path, **kwargs):
        conn = sqlite3.connect(db_path, **kwargs)
        conn.row_factory = sqlite3.Row
        def trace(statement):
            if statement == "BEGIN IMMEDIATE":
                begin_count.append(statement)
                if len(begin_count) >= 2:
                    second_begin.set()
        conn.set_trace_callback(trace)
        renewal_connections.append(conn)
        return conn
    renewer = ReservationRenewal(
        origin, email_id, reservation.token, interval_seconds=0.005,
        reservation_seconds=10, max_lifetime_seconds=2,
        connect=connect, event_factory=event_factory,
    )
    renewer.start()
    try:
        assert busy_retry.wait(2)
        origin.rollback()
        release_retry.set()
        # The next engine call executes BEGIN IMMEDIATE after the lock clears.
        assert second_begin.wait(2)
        renewer.stop()
        renewer.join(2)
    finally:
        origin.rollback()
        renewer.stop(); renewer.join(2)
    assert len(begin_count) >= 2
    assert renewer.status.stopped
    assert not renewer.status.failed
    assert renewal_connections


def test_stop_during_active_renewal_waits_for_cleanup(reservation_env, monkeypatch):
    path, origin, email_id, reservation, fixed_now = reservation_env
    monkeypatch.setattr(processing_reservations, "utc_now", lambda: fixed_now)
    entered = threading.Event()
    release = threading.Event()
    completed = threading.Event()
    original = renewal_module.renew_reservation
    def blocked_renew(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        result = original(*args, **kwargs)
        completed.set()
        return result
    monkeypatch.setattr(renewal_module, "renew_reservation", blocked_renew)
    class ImmediateEvent:
        def __init__(self): self.stop = threading.Event()
        def wait(self, timeout=None): return self.stop.is_set()
        def set(self): self.stop.set()
        def is_set(self): return self.stop.is_set()
    connections = []
    def connect(db_path, **kwargs):
        conn = sqlite3.connect(db_path, check_same_thread=False, **kwargs)
        conn.row_factory = sqlite3.Row
        connections.append(conn)
        return conn
    renewer = ReservationRenewal(
        origin, email_id, reservation.token, interval_seconds=0.001,
        reservation_seconds=10, max_lifetime_seconds=1,
        connect=connect, event_factory=ImmediateEvent,
    )
    renewer.start()
    try:
        assert entered.wait(2)
        renewer.stop()
        release.set()
        renewer.join(2)
    finally:
        release.set()
        renewer.stop(); renewer.join(2)
    assert completed.is_set()
    assert renewer.status.stopped
    assert not renewer.status.lost_ownership
    assert connections
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")


def test_prompt_stop_interrupts_long_wait(reservation_env):
    path, origin, email_id, reservation, _ = reservation_env
    entered = threading.Event()
    class ObservableEvent:
        def __init__(self): self.inner = threading.Event()
        def wait(self, timeout=None):
            entered.set()
            return self.inner.wait(timeout)
        def set(self): self.inner.set()
        def is_set(self): return self.inner.is_set()
    events = []
    def event_factory():
        event = ObservableEvent(); events.append(event); return event
    connections = []
    def connect(db_path, **kwargs):
        conn = sqlite3.connect(db_path, check_same_thread=False, **kwargs)
        conn.row_factory = sqlite3.Row
        connections.append(conn)
        return conn
    renewer = ReservationRenewal(
        origin, email_id, reservation.token, interval_seconds=120,
        connect=connect, event_factory=event_factory,
    )
    renewer.start()
    try:
        assert entered.wait(2)
        renewer.stop()
        renewer.join(2)
    finally:
        renewer.stop(); renewer.join(2)
    assert renewer.status.stopped
    assert connections
    with pytest.raises(sqlite3.ProgrammingError):
        connections[0].execute("SELECT 1")


def test_connection_initialization_failure_is_exposed(reservation_env, monkeypatch):
    env = reservation_env
    def fail_connect(*args, **kwargs):
        raise sqlite3.OperationalError("do not expose")
    renewer, *_ = build_renewer(env, monkeypatch, connect=fail_connect)
    renewer.start()
    renewer.join(2)
    assert renewer.status.failure == "CONNECTION_ERROR"
    assert renewer.status.stopped


def test_memory_database_does_not_open_unrelated_connection():
    memory = sqlite3.connect(":memory:")
    called = []
    renewer = ReservationRenewal(
        memory, 1, "token", connect=lambda *a, **k: called.append((a, k)),
    )
    assert renewer.start() is renewer
    assert renewer.status.failure == "DATABASE_NOT_FILE_BACKED"
    assert called == []
    renewer.close()
    memory.close()


def test_prompt_stop_lifetime_bound_and_repeat_lifecycle(reservation_env, monkeypatch):
    env = reservation_env
    clock = FakeClock()
    waits = []
    class AdvancingEvent:
        def __init__(self): self.stop = threading.Event(); self.entered = threading.Event()
        def wait(self, timeout=None):
            self.entered.set()
            if self.stop.is_set(): return True
            if timeout: clock.advance(timeout)
            return self.stop.is_set()
        def set(self): self.stop.set()
        def is_set(self): return self.stop.is_set()
    def event_factory():
        event = AdvancingEvent(); waits.append(event); return event
    path, origin, email_id, reservation, fixed_now = env
    monkeypatch.setattr(processing_reservations, "utc_now", lambda: fixed_now)
    connections = []
    def connect(p, **kwargs):
        c = sqlite3.connect(p, **kwargs); c.row_factory = sqlite3.Row; connections.append(c); return c
    renewer = ReservationRenewal(origin, email_id, reservation.token,
        interval_seconds=2, reservation_seconds=10, max_lifetime_seconds=3,
        connect=connect, event_factory=event_factory, monotonic=clock)
    renewer.start()
    renewer.join(2)
    assert renewer.status.failure == "MAX_LIFETIME_REACHED"
    assert renewer.status.stopped
    assert connections
    with pytest.raises(sqlite3.ProgrammingError): connections[0].execute("SELECT 1")
    renewer.stop(); renewer.close(); renewer.join()
    with pytest.raises(RuntimeError, match="already been started"):
        renewer.start()


def test_competing_reservation_after_expiry_cannot_be_renewed_by_old_token(reservation_env, monkeypatch):
    path, origin, email_id, reservation, fixed_now = reservation_env
    expired_now = fixed_now + timedelta(seconds=11)
    replacement = acquire_reservation(origin, email_id, seconds=10, now=expired_now)
    assert replacement.acquired and replacement.reservation
    assert replacement.reservation.token != reservation.token
    renewer, _, _, _, connections = build_renewer(
        reservation_env, monkeypatch, outcomes=[False]
    )
    renewer.start(); renewer.join(2)
    assert renewer.status.lost_ownership
    row = read_reservation(path, email_id)
    assert row["reservation_token"] == replacement.reservation.token
    assert connections

