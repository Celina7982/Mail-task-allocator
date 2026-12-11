"""Offline classifier and circuit breaker integration tests."""

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from mailtracker.circuit_breaker import CircuitBreaker
from mailtracker.classifier import (
    AIClassificationError,
    Classification,
    FallbackClassifier,
    extract_retry_after,
)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakePrimary:
    def __init__(self):
        self.calls = 0
        self.failure = None
        self.result = Classification(
            False, "Synthetic email", []
        )

    def classify(self, mail, today=None):
        self.calls += 1

        if self.failure is not None:
            raise self.failure

        return self.result


@pytest.fixture
def setup():
    clock = FakeClock()
    breaker = CircuitBreaker(clock=clock)
    primary = FakePrimary()

    classifier = FallbackClassifier(
        primary, breaker=breaker
    )

    return classifier, primary, breaker, clock


def expect_error(classifier, code):
    with pytest.raises(AIClassificationError) as caught:
        classifier.classify(None)

    assert caught.value.code == code
    return caught.value


def sdk_error(error_type, status, headers=None):
    request = httpx2.Request(
        "POST", "https://example.test/messages"
    )

    response = httpx2.Response(
        status,
        request=request,
        headers=headers or {},
    )

    return error_type(
        "PRIVATE_RESPONSE_TEST_MARKER",
        response=response,
        body={"private": "PRIVATE_RESPONSE_TEST_MARKER"},
    )


def test_successful_classification(setup):
    classifier, primary, breaker, clock = setup

    assert classifier.classify(None) is primary.result
    assert primary.calls == 1
    assert breaker.snapshot()["state"] == "closed"
    assert not breaker.snapshot()["request_in_flight"]


def test_rate_limit_blocks_repeated_requests(setup):
    classifier, primary, breaker, clock = setup

    primary.failure = sdk_error(
        anthropic.RateLimitError, 429,
        {"retry-after": "120"},
    )

    expect_error(classifier, "AI_RATE_LIMIT")

    assert breaker.snapshot()["state"] == "open"
    assert breaker.snapshot()["retry_in_seconds"] == 120

    for _ in range(10):
        expect_error(classifier, "AI_CIRCUIT_OPEN")

    assert primary.calls == 1


def test_successful_recovery(setup):
    classifier, primary, breaker, clock = setup

    primary.failure = AIClassificationError("AI_TIMEOUT")

    expect_error(classifier, "AI_TIMEOUT")

    clock.advance(60)
    primary.failure = None

    assert classifier.classify(None) is primary.result
    assert primary.calls == 2
    assert breaker.snapshot()["state"] == "closed"
    assert breaker.snapshot()["consecutive_failures"] == 0


def test_failed_recovery_increases_cooldown(setup):
    classifier, primary, breaker, clock = setup

    primary.failure = AIClassificationError("AI_TIMEOUT")

    expect_error(classifier, "AI_TIMEOUT")
    clock.advance(60)
    expect_error(classifier, "AI_TIMEOUT")

    assert primary.calls == 2
    assert breaker.snapshot()["retry_in_seconds"] == 120


@pytest.mark.parametrize("code", [
    "AI_MISSING_CREDENTIALS",
    "AI_AUTHENTICATION",
    "AI_PERMISSION",
    "AI_SPEND_LIMIT",
    "AI_ORG_HOLD",
    "AI_NO_ELIGIBLE_STAFF",
])
def test_persistent_failure_blocks_requests(setup, code):
    classifier, primary, breaker, clock = setup

    primary.failure = AIClassificationError(code)

    expect_error(classifier, code)

    assert breaker.snapshot()["state"] == "blocked"

    clock.advance(86400)

    expect_error(classifier, "AI_CIRCUIT_BLOCKED")

    assert primary.calls == 1


def test_authorised_reset(setup):
    classifier, primary, breaker, clock = setup

    primary.failure = AIClassificationError(
        "AI_AUTHENTICATION"
    )

    expect_error(classifier, "AI_AUTHENTICATION")

    assert breaker.reset()

    primary.failure = None

    assert classifier.classify(None) is primary.result
    assert breaker.snapshot()["state"] == "closed"


@pytest.mark.parametrize("code", [
    "AI_REFUSAL",
    "AI_INVALID_RESPONSE",
    "AI_OUTPUT_LIMIT",
    "AI_CONTENT_TOO_LARGE",
])
def test_individual_email_failure(setup, code):
    classifier, primary, breaker, clock = setup

    primary.failure = AIClassificationError(code)

    expect_error(classifier, code)

    assert breaker.snapshot()["state"] == "closed"

    primary.failure = None

    assert classifier.classify(None) is primary.result
    assert primary.calls == 2


def test_no_automatic_rule_fallback(setup):
    classifier, primary, breaker, clock = setup

    fallback = FakePrimary()

    classifier = FallbackClassifier(
        primary, fallback, breaker=breaker
    )

    primary.failure = AIClassificationError("AI_REFUSAL")

    expect_error(classifier, "AI_REFUSAL")

    assert primary.calls == 1
    assert fallback.calls == 0


def test_busy_request(setup):
    classifier, primary, breaker, clock = setup

    assert breaker.allow_request()

    expect_error(classifier, "AI_CIRCUIT_BUSY")

    assert primary.calls == 0

    breaker.record_success()


def test_interrupted_request_releases_reservation(setup):
    classifier, primary, breaker, clock = setup

    primary.failure = KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        classifier.classify(None)

    status = breaker.snapshot()

    assert not status["request_in_flight"]
    assert status["state"] == "open"
    assert status["reason"] == "AI_CONNECTION"


def test_private_sdk_error_not_exposed(setup, caplog):
    classifier, primary, breaker, clock = setup

    primary.failure = sdk_error(
        anthropic.AuthenticationError, 401
    )

    error = expect_error(
        classifier, "AI_AUTHENTICATION"
    )

    assert "PRIVATE_RESPONSE_TEST_MARKER" not in str(error)
    assert "PRIVATE_RESPONSE_TEST_MARKER" not in caplog.text
    assert error.__cause__ is None
    assert error.__suppress_context__


@pytest.mark.parametrize("headers, expected", [
    ({"retry-after": "120"}, 120),
    ({"retry-after-ms": "90000"}, 90),
    ({"retry-after": "60",
      "retry-after-ms": "120000"}, 120),
    ({"retry-after": "-1"}, None),
    ({"retry-after": "nan"}, None),
    ({"retry-after": "inf"}, None),
    ({"retry-after": "invalid"}, None),
    ({}, None),
])
def test_retry_header_extraction(headers, expected):
    error = SimpleNamespace(
        response=SimpleNamespace(headers=headers)
    )

    assert extract_retry_after(error) == expected


def test_http_date_retry_header():
    target = datetime.now(timezone.utc) + timedelta(
        seconds=180
    )

    error = SimpleNamespace(
        response=SimpleNamespace(
            headers={
                "retry-after": format_datetime(
                    target, usegmt=True
                )
            }
        )
    )

    delay = extract_retry_after(error)

    assert 170 <= delay <= 180


def test_missing_response():
    assert extract_retry_after(RuntimeError()) is None


def test_malformed_response():
    error = SimpleNamespace(
        response=SimpleNamespace(headers=None)
    )

    assert extract_retry_after(error) is None
