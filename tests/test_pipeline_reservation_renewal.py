"""Pipeline integration coverage for processing reservation renewal."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from mailtracker import db, pipeline as pipeline_module
from mailtracker.classifier import Classification, Directory, RuleClassifier
from mailtracker.config import load_config, load_staff
from mailtracker.pipeline import Pipeline, ProcessingDeferredError
from mailtracker.reservation_renewal import ReservationRenewal
from mailtracker import reservation_renewal as renewal_module

from test_tracker import make


ROOT = Path(__file__).resolve().parents[1]


class SimulatedCrash(BaseException):
    pass


@pytest.fixture
def pipeline_env(tmp_path):
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["database"] = str(tmp_path / "pipeline-renewal.db")
    cfg["mail_source"] = "graph_mailboxes"
    cfg["graph"]["sync_out_of_office"] = False
    staff = load_staff(ROOT / "staff.example.yaml")
    directory = Directory(staff)
    conn = db.connect(cfg["database"])
    db.sync_staff(conn, staff)
    pipeline = Pipeline(conn, cfg, directory, RuleClassifier(directory))
    raw = make(
        "client@example.test",
        "sipho@avemel.com",
        "Renewal integration",
        "Synthetic content for reservation renewal.",
        headers={"Message-ID": "<pipeline-renewal@example.test>"},
    )
    email_id = pipeline.store_raw(raw)
    yield conn, pipeline, email_id, tmp_path / "pipeline-renewal.db"
    conn.close()


class FakeRenewal:
    def __init__(self, _conn, _email_id, _token, *, final_status=None, **_kwargs):
        self.path = "synthetic.db"
        self._status = final_status or {
            "running": False,
            "stopped": True,
            "lost_ownership": False,
            "failed": False,
            "failure": None,
        }
        self.stop_called = False
        self.join_called = False
        self.on_join = None

    @property
    def status(self):
        return SimpleNamespace(**self._status)

    def start(self):
        self._status = {
            "running": True,
            "stopped": False,
            "lost_ownership": False,
            "failed": False,
            "failure": None,
        }
        return self

    def stop(self):
        self.stop_called = True

    def join(self, timeout=None):
        assert timeout is None
        self.join_called = True
        if self.on_join is not None:
            self.on_join()
        self._status = self.final_status

    @property
    def final_status(self):
        return self._final_status

    @final_status.setter
    def final_status(self, value):
        self._final_status = value


def install_fake_renewal(monkeypatch, final_status, on_join=None):
    instances = []

    def factory(*args, **kwargs):
        renewal = FakeRenewal(*args, **kwargs)
        renewal.final_status = final_status
        renewal.on_join = on_join
        instances.append(renewal)
        return renewal

    monkeypatch.setattr(pipeline_module, "ReservationRenewal", factory)
    return instances


class FixedClassifier:
    def __init__(self, result=None, error=None):
        self.result = result or Classification(False, "synthetic")
        self.error = error
        self.calls = 0

    def classify(self, _mail):
        self.calls += 1
        if self.error:
            raise self.error
        return self.result


def test_pipeline_waits_for_real_renewal_before_completing(pipeline_env, monkeypatch):
    conn, pipeline, email_id, path = pipeline_env
    renewed = threading.Event()
    renewal_connections = []
    renewal_paths = []
    renewal_objects = []
    observed = []
    original_renew = renewal_module.renew_reservation

    def tracked_renew(connection, target_id, token, **kwargs):
        before_renewal = connection.execute(
            "SELECT expires_at FROM email_processing_reservations "
            "WHERE email_id=?",
            (target_id,),
        ).fetchone()
        result = original_renew(connection, target_id, token, **kwargs)
        if result:
            row = connection.execute(
                "SELECT reservation_token, expires_at "
                "FROM email_processing_reservations WHERE email_id=?",
                (target_id,),
            ).fetchone()
            observed.append((
                row["reservation_token"],
                row["expires_at"],
                before_renewal["expires_at"],
                token,
            ))
            renewed.set()
        return result

    monkeypatch.setattr(renewal_module, "renew_reservation", tracked_renew)

    def factory(origin, target_id, token):
        def connect(db_path, **kwargs):
            renewal_paths.append(db_path)
            independent = sqlite3.connect(
                db_path, check_same_thread=False, **kwargs
            )
            renewal_connections.append(independent)
            return independent

        instance = ReservationRenewal(
            origin,
            target_id,
            token,
            interval_seconds=0.01,
            max_lifetime_seconds=600,
            connect=connect,
        )
        renewal_objects.append(instance)
        return instance

    monkeypatch.setattr(pipeline_module, "ReservationRenewal", factory)
    class WaitForRenewalClassifier:
        calls = 0

        def classify(self, _mail):
            self.calls += 1
            assert renewed.wait(2)
            return Classification(False, "synthetic")

    classifier = WaitForRenewalClassifier()
    pipeline.classifier = classifier
    assert pipeline.process_stored_email(email_id) == []
    assert renewed.is_set()
    assert observed and observed[0][0] == observed[0][3]
    assert observed[0][1] > observed[0][2]
    assert classifier.calls == 1
    assert renewal_objects[0].status.stopped
    assert not renewal_objects[0].status.running
    assert renewal_connections
    assert renewal_paths == [str(path)]
    with pytest.raises(sqlite3.ProgrammingError):
        renewal_connections[0].execute("SELECT 1")
    assert conn.execute(
        "SELECT processed_at FROM emails WHERE id=?", (email_id,)
    ).fetchone()[0]
    assert conn.execute(
        "SELECT 1 FROM email_processing_reservations WHERE email_id=?",
        (email_id,),
    ).fetchone() is None
    assert path.exists()


@pytest.mark.parametrize("failure", ["lost", "renewal", "unjoined"])
def test_unhealthy_renewal_defers_without_processing_writes(
    pipeline_env, monkeypatch, failure
):
    conn, pipeline, email_id, _ = pipeline_env
    status = {
        "running": failure == "unjoined",
        "stopped": failure != "unjoined",
        "lost_ownership": failure == "lost",
        "failed": failure == "renewal",
        "failure": "RENEWAL_ERROR" if failure == "renewal" else None,
    }
    def replace_reservation():
        if failure == "lost":
            with conn:
                conn.execute(
                    "UPDATE email_processing_reservations "
                    "SET reservation_token='replacement-token' WHERE email_id=?",
                    (email_id,),
                )

    renewals = install_fake_renewal(monkeypatch, status, on_join=replace_reservation)
    classifier = FixedClassifier()
    pipeline.classifier = classifier
    with pytest.raises(ProcessingDeferredError) as error:
        pipeline.process_stored_email(email_id)
    assert error.value.reason == "RESERVATION_LOST"
    assert classifier.calls == 1
    assert renewals[0].stop_called and renewals[0].join_called
    email = conn.execute(
        "SELECT processed_at, error, attempt_count FROM emails WHERE id=?",
        (email_id,),
    ).fetchone()
    assert tuple(email) == (None, None, 0)
    remaining_reservation = conn.execute(
        "SELECT 1 FROM email_processing_reservations WHERE email_id=?",
        (email_id,),
    ).fetchone()
    assert remaining_reservation is not None
    if failure == "lost":
        assert conn.execute(
            "SELECT reservation_token FROM email_processing_reservations "
            "WHERE email_id=?", (email_id,),
        ).fetchone()[0] == "replacement-token"
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_classifier_exception_stops_renewal_before_failure_write(
    pipeline_env, monkeypatch
):
    conn, pipeline, email_id, _ = pipeline_env
    healthy = {
        "running": False,
        "stopped": True,
        "lost_ownership": False,
        "failed": False,
        "failure": None,
    }
    renewals = install_fake_renewal(monkeypatch, healthy)
    pipeline.classifier = FixedClassifier(error=RuntimeError("synthetic failure"))
    with pytest.raises(RuntimeError, match="synthetic failure"):
        pipeline.process_stored_email(email_id)
    assert renewals[0].stop_called and renewals[0].join_called
    row = conn.execute(
        "SELECT error, attempt_count FROM emails WHERE id=?", (email_id,)
    ).fetchone()
    assert row["error"]
    assert row["attempt_count"] == 1
    assert conn.execute(
        "SELECT 1 FROM email_processing_reservations WHERE email_id=?",
        (email_id,),
    ).fetchone() is None


def test_baseexception_stops_and_joins_without_failure_writes(
    pipeline_env, monkeypatch
):
    conn, pipeline, email_id, _ = pipeline_env
    renewal_connections = []
    renewal_objects = []

    def factory(origin, target_id, token):
        def connect(db_path, **kwargs):
            independent = sqlite3.connect(
                db_path, check_same_thread=False, **kwargs
            )
            renewal_connections.append(independent)
            return independent

        renewal = ReservationRenewal(
            origin,
            target_id,
            token,
            interval_seconds=120,
            max_lifetime_seconds=600,
            connect=connect,
        )
        renewal_objects.append(renewal)
        return renewal

    monkeypatch.setattr(pipeline_module, "ReservationRenewal", factory)
    pipeline.classifier = FixedClassifier(error=SimulatedCrash("synthetic crash"))
    with pytest.raises(SimulatedCrash):
        pipeline.process_stored_email(email_id)
    assert renewal_objects[0].status.stopped
    assert not renewal_objects[0].status.running
    assert renewal_connections
    with pytest.raises(sqlite3.ProgrammingError):
        renewal_connections[0].execute("SELECT 1")
    row = conn.execute(
        "SELECT processed_at, error, attempt_count FROM emails WHERE id=?",
        (email_id,),
    ).fetchone()
    assert tuple(row) == (None, None, 0)
    assert conn.execute(
        "SELECT 1 FROM email_processing_reservations WHERE email_id=?",
        (email_id,),
    ).fetchone() is not None


def test_in_memory_pipeline_processes_without_renewal_failure(monkeypatch):
    cfg = load_config(ROOT / "config.example.yaml")
    cfg["mail_source"] = "graph_mailboxes"
    staff = load_staff(ROOT / "staff.example.yaml")
    directory = Directory(staff)
    conn = db.connect(":memory:")
    try:
        db.sync_staff(conn, staff)
        pipeline = Pipeline(conn, cfg, directory, RuleClassifier(directory))
        raw = make(
            "client@example.test", "sipho@avemel.com", "Memory",
            "Synthetic in-memory processing.",
            headers={"Message-ID": "<pipeline-memory-renewal@example.test>"},
        )
        email_id = pipeline.store_raw(raw)
        pipeline.classifier = FixedClassifier()
        instances = []
        original = pipeline_module.ReservationRenewal

        def factory(*args, **kwargs):
            renewal = original(*args, **kwargs)
            instances.append(renewal)
            return renewal

        monkeypatch.setattr(pipeline_module, "ReservationRenewal", factory)
        assert pipeline.process_stored_email(email_id) == []
        assert instances[0].path is None
        assert instances[0].status.failure == "DATABASE_NOT_FILE_BACKED"
        assert conn.execute(
            "SELECT processed_at FROM emails WHERE id=?", (email_id,)
        ).fetchone()[0]
        assert conn.execute(
            "SELECT 1 FROM email_processing_reservations WHERE email_id=?",
            (email_id,),
        ).fetchone() is None
    finally:
        conn.close()
