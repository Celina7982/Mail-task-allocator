"""Independent circuit breaker regression tests."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from mailtracker.circuit_breaker import CircuitBreaker


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def breaker(clock):
    return CircuitBreaker(clock=clock)


def test_initial_state(breaker):
    assert breaker.snapshot() == {
        "state": "closed",
        "consecutive_failures": 0,
        "reason": None,
        "retry_in_seconds": None,
        "request_in_flight": False,
    }


def test_successful_request(breaker):
    assert breaker.allow_request()
    breaker.record_success()
    assert breaker.snapshot()["state"] == "closed"
    assert breaker.snapshot()["consecutive_failures"] == 0
    assert not breaker.snapshot()["request_in_flight"]


@pytest.mark.parametrize("code", [
    "AI_RATE_LIMIT",
    "AI_TIMEOUT",
    "AI_CONNECTION",
    "AI_OVERLOADED",
    "AI_SERVER_ERROR",
])
def test_temporary_failures(breaker, code):
    assert breaker.allow_request()
    breaker.record_failure(code)

    status = breaker.snapshot()

    assert status["state"] == "open"
    assert status["reason"] == code
    assert status["retry_in_seconds"] == 60
    assert status["consecutive_failures"] == 1
    assert not breaker.allow_request()


def test_active_cooldown(breaker, clock):
    assert breaker.allow_request()
    breaker.record_failure("AI_RATE_LIMIT")

    clock.advance(59)

    assert not breaker.allow_request()
    assert breaker.snapshot()["retry_in_seconds"] == 1


def test_half_open_recovery(breaker, clock):
    assert breaker.allow_request()
    breaker.record_failure("AI_TIMEOUT")

    clock.advance(60)

    assert breaker.allow_request()
    assert breaker.snapshot()["state"] == "half_open"
    assert not breaker.allow_request()

    breaker.record_success()

    assert breaker.snapshot()["state"] == "closed"
    assert breaker.snapshot()["consecutive_failures"] == 0
    assert breaker.snapshot()["reason"] is None


def test_exponential_backoff(breaker, clock):
    delays = [60, 120, 240, 480, 900, 900]

    for count, delay in enumerate(delays, 1):
        assert breaker.allow_request()
        breaker.record_failure("AI_SERVER_ERROR")

        status = breaker.snapshot()

        assert status["state"] == "open"
        assert status["consecutive_failures"] == count
        assert status["retry_in_seconds"] == delay
        assert not breaker.allow_request()

        clock.advance(delay)


def test_longer_server_retry_interval(breaker):
    assert breaker.allow_request()
    breaker.record_failure(
        "AI_RATE_LIMIT", retry_after=1800
    )

    assert breaker.snapshot()["retry_in_seconds"] == 1800


def test_shorter_server_retry_interval(breaker):
    assert breaker.allow_request()
    breaker.record_failure(
        "AI_RATE_LIMIT", retry_after=10
    )

    assert breaker.snapshot()["retry_in_seconds"] == 60


@pytest.mark.parametrize("value", [
    -1, float("nan"), float("inf"), "invalid"
])
def test_invalid_server_retry_interval(breaker, value):
    assert breaker.allow_request()
    breaker.record_failure(
        "AI_RATE_LIMIT", retry_after=value
    )

    assert breaker.snapshot()["retry_in_seconds"] == 60


@pytest.mark.parametrize("code", [
    "AI_MISSING_CREDENTIALS",
    "AI_CREDENTIALS",
    "AI_AUTHENTICATION",
    "AI_PERMISSION",
    "AI_SPEND_LIMIT",
    "AI_ORG_HOLD",
    "AI_NOT_FOUND",
    "AI_NO_ELIGIBLE_STAFF",
    "AI_INITIALIZATION",
])
def test_persistent_failure(breaker, clock, code):
    assert breaker.allow_request()
    breaker.record_failure(code)

    assert breaker.snapshot()["state"] == "blocked"
    assert breaker.snapshot()["reason"] == code
    assert breaker.snapshot()["retry_in_seconds"] is None

    clock.advance(86400)

    assert not breaker.allow_request()

    assert breaker.reset()
    assert breaker.snapshot()["state"] == "closed"
    assert breaker.allow_request()

    breaker.record_success()


@pytest.mark.parametrize("code", [
    "AI_REFUSAL",
    "AI_OUTPUT_LIMIT",
    "AI_INVALID_RESPONSE",
    "AI_CONTENT_TOO_LARGE",
    "AI_BAD_REQUEST",
])
def test_individual_email_failure(breaker, code):
    assert breaker.allow_request()
    breaker.record_failure(code)

    assert breaker.snapshot()["state"] == "closed"
    assert breaker.allow_request()

    breaker.record_success()


@pytest.mark.parametrize("base, maximum", [
    (0, 900),
    (-1, 900),
    (100, 60),
    (float("nan"), 900),
    (60, float("inf")),
])
def test_invalid_configuration(base, maximum):
    with pytest.raises(ValueError):
        CircuitBreaker(
            base_seconds=base,
            max_seconds=maximum,
        )


def test_reset_during_request(breaker):
    assert breaker.allow_request()
    assert not breaker.reset()
    assert breaker.snapshot()["request_in_flight"]

    breaker.record_success()

    assert breaker.reset()


def test_concurrent_request_reservation(breaker):
    barrier = Barrier(8)

    def attempt():
        barrier.wait(timeout=10)
        return breaker.allow_request()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _: attempt(), range(8)
        ))

    assert sum(results) == 1
    breaker.record_success()


def test_concurrent_half_open_reservation(breaker, clock):
    assert breaker.allow_request()
    breaker.record_failure("AI_OVERLOADED")

    clock.advance(60)

    barrier = Barrier(8)

    def attempt():
        barrier.wait(timeout=10)
        return breaker.allow_request()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _: attempt(), range(8)
        ))

    assert sum(results) == 1
    assert breaker.snapshot()["state"] == "half_open"

    breaker.record_success()


def test_success_without_reservation(breaker):
    with pytest.raises(RuntimeError):
        breaker.record_success()


def test_failure_without_reservation(breaker):
    with pytest.raises(RuntimeError):
        breaker.record_failure("AI_TIMEOUT")
