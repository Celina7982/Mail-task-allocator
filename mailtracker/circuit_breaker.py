"""Thread-safe circuit breaker for AI classification."""

import math
import threading
import time


class CircuitBreaker:
    """Control temporary and persistent AI service failures."""

    TEMPORARY_ERRORS = frozenset({
        "AI_RATE_LIMIT",
        "AI_TIMEOUT",
        "AI_CONNECTION",
        "AI_OVERLOADED",
        "AI_SERVER_ERROR",
    })

    BLOCKING_ERRORS = frozenset({
        "AI_MISSING_CREDENTIALS",
        "AI_CREDENTIALS",
        "AI_AUTHENTICATION",
        "AI_PERMISSION",
        "AI_SPEND_LIMIT",
        "AI_ORG_HOLD",
        "AI_NOT_FOUND",
        "AI_NO_ELIGIBLE_STAFF",
        "AI_INITIALIZATION",
    })

    def __init__(
        self,
        *,
        base_seconds=60,
        max_seconds=900,
        clock=time.monotonic,
    ):
        if not (
            math.isfinite(base_seconds)
            and math.isfinite(max_seconds)
            and 0 < base_seconds <= max_seconds
        ):
            raise ValueError("Invalid cooldown configuration")

        self.base_seconds = base_seconds
        self.max_seconds = max_seconds
        self.clock = clock
        self.lock = threading.Lock()

        self._state = "closed"
        self._failures = 0
        self._retry_at = None
        self._reason = None
        self._in_flight = False

    def allow_request(self):
        """Reserve permission for one classification attempt."""

        with self.lock:
            if self._in_flight:
                return False

            if self._state == "blocked":
                return False

            if self._state == "open":
                if self.clock() < self._retry_at:
                    return False

                self._state = "half_open"

            self._in_flight = True
            return True

    def record_success(self):
        """Close the circuit after a successful request."""

        with self.lock:
            if not self._in_flight:
                raise RuntimeError("No active AI request")

            self._state = "closed"
            self._failures = 0
            self._retry_at = None
            self._reason = None
            self._in_flight = False

    def record_failure(self, code, *, retry_after=None):
        """Apply a controlled failure policy."""

        with self.lock:
            if not self._in_flight:
                raise RuntimeError("No active AI request")

            self._in_flight = False

            if code in self.BLOCKING_ERRORS:
                self._state = "blocked"
                self._reason = code
                self._retry_at = None
                return

            if code in self.TEMPORARY_ERRORS:
                self._failures += 1

                exponent = min(self._failures - 1, 30)

                delay = min(
                    self.max_seconds,
                    self.base_seconds * (2 ** exponent),
                )

                if retry_after is not None:
                    if (
                        isinstance(retry_after, (int, float))
                        and math.isfinite(retry_after)
                        and retry_after >= 0
                    ):
                        delay = max(delay, retry_after)

                self._state = "open"
                self._reason = code
                self._retry_at = self.clock() + delay
                return

            # Individual email failures must not open
            # the global service circuit.
            self._state = "closed"
            self._failures = 0
            self._retry_at = None
            self._reason = None

    def reset(self):
        """Reset after an authorised configuration correction."""

        with self.lock:
            if self._in_flight:
                return False

            self._state = "closed"
            self._failures = 0
            self._retry_at = None
            self._reason = None

            return True

    def snapshot(self):
        """Return safe operational status information."""

        with self.lock:
            remaining = None

            if self._retry_at is not None:
                remaining = max(
                    0,
                    math.ceil(self._retry_at - self.clock()),
                )

            return {
                "state": self._state,
                "consecutive_failures": self._failures,
                "reason": self._reason,
                "retry_in_seconds": remaining,
                "request_in_flight": self._in_flight,
            }
