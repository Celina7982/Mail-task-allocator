import gc
import sqlite3
import threading

from pathlib import Path
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing

import pytest

from mailtracker import db
from mailtracker import pipeline as pipeline_module
from mailtracker import processing_reservations as engine
from mailtracker import recovery_policy

from mailtracker.classifier import Directory, RuleClassifier
from mailtracker.config import load_config, load_staff
from mailtracker.pipeline import Pipeline

from test_tracker import make


ROOT = Path(__file__).resolve().parents[1]

START = datetime(
    2026, 11, 30, 8, 0,
    tzinfo=timezone.utc,
)

ADVANCED = START + timedelta(seconds=20)


class ControlledClock:

    def __init__(self):
        self.current = START
        self.lock = threading.Lock()

    def now(self):
        with self.lock:
            return self.current

    def advance(self):
        with self.lock:
            self.current = ADVANCED


class SimulatedInterruption(BaseException):
    pass


def interrupt_classification(*args, **kwargs):
    raise SimulatedInterruption()


@pytest.mark.parametrize(
    "mode,expected_start,expected_remaining",
    [
        ("engine_default_clock", ADVANCED, 600),
        ("engine_explicit_clock", START, 580),
        ("pipeline_clock", ADVANCED, 600),
    ],
)
def test_reservation_clock_under_write_lock(
    tmp_path,
    monkeypatch,
    mode,
    expected_start,
    expected_remaining,
):

    database_path = (tmp_path / "timing.db").resolve()

    assert database_path.is_relative_to(
        tmp_path.resolve()
    )

    assert database_path != (
        ROOT / "data/development.db"
    ).resolve()

    cfg = load_config(ROOT / "config.example.yaml")

    cfg["database"] = str(database_path)
    cfg["mail_source"] = "graph_mailboxes"
    cfg["graph"]["sync_out_of_office"] = False

    staff = load_staff(ROOT / "staff.example.yaml")

    directory = Directory(staff)

    raw = make(
        "client@c.com",
        "sipho@avemel.com",
        "Invoice",
        "Please send the invoice.",
        headers={
            "Message-ID": f"<clock-{mode}@c>"
        },
    )

    clock = ControlledClock()

    with ExitStack() as stack:

        conn = stack.enter_context(
            closing(db.connect(str(database_path)))
        )

        db.sync_staff(conn, staff)

        classifier = RuleClassifier(directory)

        pipeline = Pipeline(
            conn,
            cfg,
            directory,
            classifier,
        )

        email_id = pipeline.store_raw(raw)

        assert not conn.in_transaction

        holder = stack.enter_context(
            closing(
                db.connect(
                    str(database_path),
                    initialize=False,
                )
            )
        )

        assert holder is not conn

        begin_requested = threading.Event()

        def trace(statement):
            if statement.strip().upper() == "BEGIN IMMEDIATE":
                begin_requested.set()

        conn.set_trace_callback(trace)

        stack.callback(
            conn.set_trace_callback,
            None,
        )

        monkeypatch.setattr(
            engine,
            "utc_now",
            clock.now,
        )

        monkeypatch.setattr(
            pipeline_module,
            "utc_now",
            clock.now,
        )

        monkeypatch.setattr(
            recovery_policy,
            "utc_now",
            clock.now,
        )

        monkeypatch.setattr(
            classifier,
            "classify",
            interrupt_classification,
        )

        def worker():

            if mode == "engine_default_clock":

                decision = engine.acquire_reservation(
                    conn,
                    email_id,
                )

                assert decision.acquired
                return

            if mode == "engine_explicit_clock":

                decision = engine.acquire_reservation(
                    conn,
                    email_id,
                    now=clock.now(),
                )

                assert decision.acquired
                return

            if mode == "pipeline_clock":

                try:
                    pipeline.process_stored_email(email_id)

                except SimulatedInterruption:
                    return

                raise AssertionError(
                    "Expected synthetic interruption"
                )

            raise AssertionError("Unknown timing scenario")

        with ThreadPoolExecutor(max_workers=1) as executor:

            holder.execute("BEGIN IMMEDIATE")

            try:

                assert holder.in_transaction

                future = executor.submit(worker)

                assert begin_requested.wait(timeout=10), (
                    "Worker did not request database lock"
                )

                assert not future.done(), (
                    "Worker completed before lock release"
                )

                clock.advance()

                assert clock.now() == ADVANCED

            finally:

                holder.rollback()

            future.result(timeout=40)

        conn.set_trace_callback(None)

        row = conn.execute(
            "SELECT reserved_at, expires_at "
            "FROM email_processing_reservations "
            "WHERE email_id=?",
            (email_id,),
        ).fetchone()

        assert row is not None

        reserved_at = datetime.fromisoformat(
            row["reserved_at"]
        )

        expires_at = datetime.fromisoformat(
            row["expires_at"]
        )

        duration = (
            expires_at - reserved_at
        ).total_seconds()

        remaining = (
            expires_at - clock.now()
        ).total_seconds()

        assert duration == 600
        assert reserved_at == expected_start
        assert remaining == expected_remaining

        print()
        print("Scenario:", mode)
        print("Reservation start:", reserved_at.isoformat())
        print("Current clock:", clock.now().isoformat())
        print("Configured duration:", duration)
        print("Remaining duration:", remaining)

        email = conn.execute(
            "SELECT processed_at, recovery_state, "
            "attempt_count FROM emails WHERE id=?",
            (email_id,),
        ).fetchone()

        assert email is not None
        assert email["processed_at"] is None
        assert email["recovery_state"] == "PENDING"
        assert email["attempt_count"] == 0

        for table in ("tasks", "task_events"):

            assert conn.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0] == 0

        assert not conn.in_transaction
        assert not holder.in_transaction

        assert conn.execute(
            "PRAGMA integrity_check"
        ).fetchone()[0] == "ok"

        assert not conn.execute(
            "PRAGMA foreign_key_check"
        ).fetchall()

    # Explicit connection closure verification.

    for connection in (conn, holder):

        with pytest.raises(
            sqlite3.ProgrammingError,
            match="closed",
        ):
            connection.execute("SELECT 1")

    del pipeline
    del classifier
    del conn
    del holder

    gc.collect()

    for path in (
        database_path,
        Path(str(database_path) + "-wal"),
        Path(str(database_path) + "-shm"),
        Path(str(database_path) + "-journal"),
    ):

        if path.exists():
            path.unlink()

        assert not path.exists()

    print("Database connections closed: PASS")
    print("Temporary SQLite files removed: PASS")
    print("Reservation clock timing: PASS")
