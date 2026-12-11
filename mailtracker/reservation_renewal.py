"""Bounded background renewal for a stored-email processing reservation.

The helper owns a dedicated SQLite connection and thread. It is intentionally
not wired into Pipeline; callers must inspect ``status`` and stop/join it.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .processing_reservations import DEFAULT_RESERVATION_SECONDS, renew_reservation


DEFAULT_RENEWAL_INTERVAL_SECONDS = 120
DEFAULT_MAX_LIFETIME_SECONDS = DEFAULT_RESERVATION_SECONDS


@dataclass(frozen=True)
class RenewalStatus:
    running: bool
    stopped: bool
    lost_ownership: bool
    failed: bool
    failure: str | None


def database_path(conn: sqlite3.Connection) -> str | None:
    """Return the main DB path for this connection, or None for memory/temp DBs."""
    rows = conn.execute("PRAGMA database_list").fetchall()
    main = next((row for row in rows if row[1] == "main"), None)
    if main is None:
        return None
    path = main[2]
    return path if isinstance(path, str) and path else None


class ReservationRenewal:
    """Renew one token until stopped, ownership is lost, or its bound expires.

    The finite default lifetime is one 600-second reservation window, measured
    monotonically from start. This bounds orphaned/stalled work; integration
    must decide whether to expose an explicit, still-finite larger limit.
    """

    def __init__(
        self,
        originating_connection: sqlite3.Connection,
        email_id: int,
        token: str,
        *,
        interval_seconds: float = DEFAULT_RENEWAL_INTERVAL_SECONDS,
        reservation_seconds: int = DEFAULT_RESERVATION_SECONDS,
        max_lifetime_seconds: float = DEFAULT_MAX_LIFETIME_SECONDS,
        connect: Callable[..., sqlite3.Connection] = sqlite3.connect,
        event_factory: Callable[[], threading.Event] = threading.Event,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if interval_seconds <= 0 or max_lifetime_seconds <= 0:
            raise ValueError("Renewal interval and lifetime must be positive")
        if reservation_seconds <= 0:
            raise ValueError("Reservation duration must be positive")
        self.path = database_path(originating_connection)
        self.email_id = email_id
        self.token = token
        self.interval_seconds = float(interval_seconds)
        self.reservation_seconds = reservation_seconds
        self.max_lifetime_seconds = float(max_lifetime_seconds)
        self._connect = connect
        self._event_factory = event_factory
        self._monotonic = monotonic
        self._stop_event = event_factory()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._started_at: float | None = None
        self._deadline: float | None = None
        self._stopped = False
        self._lost_ownership = False
        self._failure: str | None = None

    @property
    def status(self) -> RenewalStatus:
        with self._lock:
            thread = self._thread
            return RenewalStatus(
                running=thread is not None and thread.is_alive() and not self._stopped,
                stopped=self._stopped,
                lost_ownership=self._lost_ownership,
                failed=self._failure is not None,
                failure=self._failure,
            )

    def start(self) -> "ReservationRenewal":
        with self._lock:
            if self._thread is not None:
                raise RuntimeError("Renewal has already been started")
            if self.path is None:
                self._failure = "DATABASE_NOT_FILE_BACKED"
                self._stopped = True
                return self
            self._started_at = self._monotonic()
            self._deadline = self._started_at + self.max_lifetime_seconds
            thread = threading.Thread(
                target=self._run,
                name=f"reservation-renewal-{self.email_id}",
                daemon=False,
            )
            self._thread = thread
            try:
                thread.start()
            except Exception:
                self._failure = "THREAD_START_FAILED"
                self._stopped = True
                self._thread = None
                raise
        return self

    def stop(self) -> None:
        self._stop_event.set()

    def join(self, timeout: float | None = None) -> None:
        """Wait for termination; no timeout means deterministic full join."""
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def close(self) -> None:
        self.stop()
        self.join()

    def __enter__(self) -> "ReservationRenewal":
        return self.start()

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def _set_failure(self, safe_code: str) -> None:
        with self._lock:
            self._failure = safe_code

    def _run(self) -> None:
        connection: sqlite3.Connection | None = None
        try:
            # connect(timeout=...) bounds SQLite busy waits and remains injectable.
            connection = self._connect(
                self.path, timeout=min(self.interval_seconds, 5.0)
            )
            connection.row_factory = sqlite3.Row
            while True:
                assert self._deadline is not None
                remaining = self._deadline - self._monotonic()
                if remaining <= 0:
                    self._set_failure("MAX_LIFETIME_REACHED")
                    return
                if self._stop_event.wait(min(self.interval_seconds, remaining)):
                    return
                # Do not begin a potentially blocking SQLite operation once
                # the finite processing lifetime has elapsed.
                if self._monotonic() >= self._deadline:
                    self._set_failure("MAX_LIFETIME_REACHED")
                    return
                try:
                    owned = renew_reservation(
                        connection,
                        self.email_id,
                        self.token,
                        seconds=self.reservation_seconds,
                    )
                except sqlite3.OperationalError as exc:
                    # Busy/locked errors can be transient. Other operational
                    # failures stop renewal and are exposed without exception text.
                    code = getattr(exc, "sqlite_errorcode", None)
                    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        remaining = self._deadline - self._monotonic()
                        if remaining <= 0:
                            self._set_failure("MAX_LIFETIME_REACHED")
                            return
                        if self._stop_event.wait(min(1.0, remaining)):
                            return
                        continue
                    self._set_failure("SQLITE_OPERATIONAL_ERROR")
                    return
                except Exception:
                    self._set_failure("RENEWAL_ERROR")
                    return
                if not owned:
                    with self._lock:
                        self._lost_ownership = True
                    return
        except Exception:
            self._set_failure("CONNECTION_ERROR")
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    self._set_failure("CONNECTION_CLOSE_ERROR")
            with self._lock:
                self._stopped = True


__all__ = [
    "DEFAULT_RENEWAL_INTERVAL_SECONDS",
    "DEFAULT_MAX_LIFETIME_SECONDS",
    "RenewalStatus",
    "ReservationRenewal",
    "database_path",
]
