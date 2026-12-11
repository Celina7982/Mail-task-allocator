"""Regression tests for email classification and scheduling."""

from datetime import date, datetime

import pytest

from mailtracker.scheduling import Calendar, extract_deadline

RECEIVED = datetime(2026, 11, 25, 9, 0)
CALENDAR = Calendar(workday_hours=7)


@pytest.mark.parametrize("text, expected", [
    (
        "Please prepare the report by Friday, 27 November 2026.",
        date(2026, 11, 27),
    ),
    (
        "Please urgently review the maintenance records "
        "by Thursday, 26 November 2026.",
        date(2026, 11, 26),
    ),
    (
        "Urgent: please complete this by next Tuesday.",
        date(2026, 12, 1),
    ),
    (
        "Please complete this urgently by end of month.",
        date(2026, 11, 30),
    ),
    (
        "Please complete this urgently within 3 working days.",
        date(2026, 11, 30),
    ),
    (
        "Please complete this ASAP.",
        date(2026, 11, 25),
    ),
])
def test_deadline_precedence(text, expected):
    actual, reason = extract_deadline(
        text, RECEIVED, CALENDAR
    )
    assert actual == expected, (
        f"Expected {expected}, received {actual}; "
        f"matched phrase: {reason}"
    )
