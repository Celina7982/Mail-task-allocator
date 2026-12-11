"""Deadline extraction and timeline allocation."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from dateutil import parser as dateparser

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
PRIORITIES = ("urgent", "high", "normal", "low")


class Calendar:
    def __init__(self, workdays=(0, 1, 2, 3, 4), holidays=(), workday_hours: float = 7):
        self.workdays = set(workdays)
        self.holidays = {date.fromisoformat(str(h)) for h in holidays}
        self.workday_hours = float(workday_hours)

    def is_workday(self, d: date) -> bool:
        return d.weekday() in self.workdays and d not in self.holidays

    def next_workday(self, d: date) -> date:
        while not self.is_workday(d):
            d += timedelta(days=1)
        return d

    def add_workdays(self, d: date, n: int) -> date:
        d = self.next_workday(d)
        while n > 0:
            d += timedelta(days=1)
            if self.is_workday(d):
                n -= 1
        return d

    def sub_workdays(self, d: date, n: int) -> date:
        while n > 0:
            d -= timedelta(days=1)
            if self.is_workday(d):
                n -= 1
        return d

    def workdays_between(self, start: date, end: date) -> int:
        """Working days from start to end inclusive."""
        if end < start:
            return 0
        return sum(1 for i in range((end - start).days + 1) if self.is_workday(start + timedelta(days=i)))


# ---------------------------------------------------------------- deadline text

_MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_DATE_TOKEN = (
    rf"(?:\d{{4}}-\d{{1,2}}-\d{{1,2}}"
    rf"|\d{{1,2}}[/.]\d{{1,2}}(?:[/.]\d{{2,4}})?"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTHS}(?:,?\s+\d{{4}})?"
    rf"|{_MONTHS}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?)"
)
_DEADLINE_LEAD = r"(?:by|before|due(?:\s+(?:on|by))?|deadline(?:\s+is)?:?|no later than|until|on or before|latest)"


def extract_deadline(text: str, received: datetime, cal: Calendar) -> tuple[date | None, str]:
    """Find a deadline expressed in free text. Returns (date, matched phrase)."""
    t = text.lower()
    today = received.date()

    m = re.search(
        rf"{_DEADLINE_LEAD}\s+(?:the\s+)?"
        rf"(?:(?:{'|'.join(WEEKDAYS)}),?\s+)?"
        rf"({_DATE_TOKEN})", t
    )
    if m:
        d = _parse_date(m.group(1), received)
        if d:
            return d, m.group(0)

    m = re.search(r"\b(tomorrow|tmrw)\b", t)
    if m:
        return cal.next_workday(today + timedelta(days=1)), m.group(0)

    m = re.search(rf"{_DEADLINE_LEAD}\s+(?:this\s+|next\s+)?({'|'.join(WEEKDAYS)})", t)
    if m:
        target = WEEKDAYS.index(m.group(1))
        if "next " in m.group(0):
            delta = (7 - today.weekday()) + target          # that weekday in next calendar week
        else:
            delta = (target - today.weekday()) % 7          # 0 = today
        return today + timedelta(days=delta), m.group(0)

    m = re.search(r"\b(?:by |before )?(?:the )?end of (?:the |this )?week\b|\beow\b", t)
    if m:
        friday = today + timedelta(days=(4 - today.weekday()) % 7)
        return friday, m.group(0)

    m = re.search(r"\b(?:by |before )?next week\b", t)
    if m:
        return today + timedelta(days=(4 - today.weekday()) % 7 + 7), m.group(0)

    m = re.search(r"\b(?:by |before )?(?:the )?end of (?:the |this )?month\b", t)
    if m:
        first_next = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
        return first_next - timedelta(days=1), m.group(0)

    m = re.search(r"\bwithin\s+(\d+|one|two|three|four|five|seven|ten|fourteen)\s+(working |business )?(day|week)s?\b", t)
    if m:
        words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "seven": 7, "ten": 10, "fourteen": 14}
        n = int(words.get(m.group(1), m.group(1)))
        if m.group(3) == "week":
            return today + timedelta(weeks=n), m.group(0)
        if m.group(2):
            return cal.add_workdays(today, n), m.group(0)
        return today + timedelta(days=n), m.group(0)

    m = re.search(rf"\b(?:due|deadline)\b[^.\n]{{0,20}}?({_DATE_TOKEN})", t)
    if m:
        d = _parse_date(m.group(1), received)
        if d:
            return d, m.group(0)

    m = re.search(r"\b(today|end of (?:the )?day|eod|cob|close of business)\b", t)
    if m:
        return cal.next_workday(today), m.group(0)

    m = re.search(r"\b(asap|as soon as possible|immediately|urgently|right away)\b", t)
    if m:
        return cal.next_workday(today), m.group(0)

    return None, ""


def _parse_date(token: str, received: datetime) -> date | None:
    token = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", token).replace(" of ", " ")
    try:
        iso = bool(re.match(r"\d{4}-", token))
        d = dateparser.parse(token, dayfirst=not iso, default=received.replace(hour=0, minute=0)).date()
    except (ValueError, OverflowError):
        return None
    # "by 3 March" written in December means next year.
    if d < received.date() - timedelta(days=1) and not re.search(r"\d{4}", token):
        d = d.replace(year=d.year + 1)
    return d


# ---------------------------------------------------------------- allocation

@dataclass
class Allocation:
    due_date: date
    planned_start: date
    due_source: str          # "email" or "default"
    due_reason: str
    at_risk: bool


def allocate(
    *,
    received: datetime,
    priority: str,
    estimated_hours: float,
    explicit_due: date | None,
    due_reason: str,
    open_load_hours: float,
    cal: Calendar,
    turnaround: dict,
) -> Allocation:
    """Pick due date and planned start for a new task.

    - A deadline stated in the email wins (never earlier than the day it arrived).
    - Otherwise the due date is the priority's turnaround in working days, pushed out
      if the assignee's existing open workload would not fit before it.
    - The planned start is the latest working day that still leaves enough hours.
    - at_risk is set when the assignee's open work plus this task exceeds the hours
      available before the due date.
    """
    today = received.date()
    start_floor = cal.next_workday(today)
    days_needed = max(1, math.ceil(estimated_hours / cal.workday_hours))

    if explicit_due:
        due = max(explicit_due, today)
        source = "email"
    else:
        days = int(turnaround.get(priority, turnaround.get("normal", 5)))
        due = cal.add_workdays(today, days)
        if priority in ("normal", "low"):
            backlog_days = math.ceil((open_load_hours + estimated_hours) / cal.workday_hours)
            due = max(due, cal.add_workdays(today, backlog_days))
        source = "default"
        due_reason = due_reason or f"{priority} priority: {days} working day turnaround"

    last_workday = due
    while not cal.is_workday(last_workday) and last_workday > today:
        last_workday -= timedelta(days=1)
    planned = cal.sub_workdays(last_workday, days_needed - 1)
    planned = max(planned, start_floor)
    available = cal.workdays_between(start_floor, due) * cal.workday_hours
    at_risk = (open_load_hours + estimated_hours) > available
    return Allocation(due, planned, source, due_reason, at_risk)
