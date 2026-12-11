"""Workload checks so allocations don't clash.

A person's capacity between today and a task's due date is
    working days in that window x workday_hours.
Their commitment in the window is the share of each open task they're on
(lead or team member; a task's hours are split evenly across its team),
pro-rated by how much of that task's start..due span falls inside the window.
Overdue work counts in full. Someone "fits" a task when the free hours in the
window cover the task's estimate.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from .scheduling import Calendar


@dataclass
class Availability:
    email: str
    capacity: float
    committed: float
    needed: float
    due: date
    next_fit: date | None = None  # earliest due date that would fit, when it doesn't fit now
    away_until: date | None = None  # on leave today, back after this date

    @property
    def free(self) -> float:
        return round(max(self.capacity - self.committed, 0.0), 1)

    @property
    def fits(self) -> bool:
        return self.capacity - self.committed >= self.needed - 1e-9

    def label(self) -> str:
        if self.fits:
            return f"{self.free:g}h free before due - OK"
        if self.away_until:
            msg = f"on leave until {self.away_until:%a %d %b}"
            return msg + (f"; free by {self.next_fit:%a %d %b}" if self.next_fit else "")
        msg = f"overloaded: {self.free:g}h free, needs {self.needed:g}h"
        if self.next_fit:
            msg += f"; free by {self.next_fit:%a %d %b}"
        return msg


# ------------------------------------------------------------------ leave

OPEN_ENDED_DAYS = 14   # an out-of-office with no end date is assumed to last this long from today


def leave_periods(conn, email: str, today: date | None = None) -> list[tuple[date, date, str, str]]:
    """(start, end, reason, source) for a person's leave that hasn't finished yet."""
    today = today or date.today()
    out = []
    for r in conn.execute("SELECT start_date, end_date, reason, source FROM leave WHERE staff_email=? "
                          "AND (end_date IS NULL OR end_date>=?) ORDER BY start_date", (email, today.isoformat())):
        start = date.fromisoformat(r["start_date"])
        end = date.fromisoformat(r["end_date"]) if r["end_date"] else max(today, start) + timedelta(days=OPEN_ENDED_DAYS)
        out.append((start, end, r["reason"] or "", r["source"]))
    return out


def leave_days(conn, email: str, start: date, end: date, cal: Calendar, today: date | None = None) -> int:
    """Working days between start and end (inclusive) the person is away."""
    days = set()
    for ls, le, _, _ in leave_periods(conn, email, today):
        d = max(ls, start)
        while d <= min(le, end):
            if cal.is_workday(d):
                days.add(d)
            d += timedelta(days=1)
    return len(days)


def away_on(conn, email: str, day: date) -> tuple[date, date, str, str] | None:
    """The leave period covering `day`, if any."""
    for p in leave_periods(conn, email, day):
        if p[0] <= day <= p[1]:
            return p
    return None


# ------------------------------------------------------------------ workload

def _open_work(conn, email: str, exclude: int | None):
    return conn.execute(
        """SELECT t.id, t.estimated_hours, t.planned_start, t.due_date,
                  (SELECT COUNT(*) FROM task_members m WHERE m.task_id=t.id) AS n_members
           FROM tasks t
           WHERE t.status!='done' AND t.needs_delegation=0 AND t.id IS NOT ?
             AND (t.staff_email=? OR t.id IN (SELECT task_id FROM task_members WHERE staff_email=?))""",
        (exclude, email, email)).fetchall()


def committed_hours(conn, email: str, start: date, end: date, cal: Calendar, exclude: int | None = None) -> float:
    total = 0.0
    for r in _open_work(conn, email, exclude):
        share = float(r["estimated_hours"]) / (1 + int(r["n_members"]))
        due = date.fromisoformat(r["due_date"])
        s = max(date.fromisoformat(r["planned_start"] or r["due_date"]), start)
        e = max(due, start)          # overdue work is due now
        s = min(s, e)
        span = max(cal.workdays_between(s, e), 1)
        overlap = cal.workdays_between(max(s, start), min(e, end))
        total += share * min(overlap / span, 1.0)
    return total


def availability(conn, email: str, hours: float, due: date, cal: Calendar, today: date | None = None,
                 exclude: int | None = None, look_ahead_days: int = 90) -> Availability:
    today = today or date.today()
    start = cal.next_workday(today)

    def check(d: date) -> Availability:
        days = cal.workdays_between(start, d) - leave_days(conn, email, start, d, cal, today)
        cap = max(days, 0) * cal.workday_hours
        return Availability(email, cap, committed_hours(conn, email, start, d, cal, exclude), float(hours), d)

    a = check(max(due, today))
    away = away_on(conn, email, start)
    if away:
        a.away_until = away[1]
    if not a.fits:
        d = max(due, start)
        for _ in range(look_ahead_days):
            d = cal.add_workdays(d, 1)
            if check(d).fits:
                a.next_fit = d
                break
    return a


def _field(p, name):
    try:
        return p[name]
    except (KeyError, IndexError, TypeError):
        return getattr(p, name, "")


def fit_score(person, text: str) -> int:
    """How well a person's job matches the task text (same idea as email routing)."""
    text = (text or "").lower()
    functions = _field(person, "functions") or []
    if isinstance(functions, str):
        functions = [f.strip() for f in functions.split(",") if f.strip()]
    score = sum(3 * len(re.findall(rf"\b{re.escape(f.lower())}", text)) for f in functions)
    jd = (_field(person, "job_description") or "") + " " + (_field(person, "title") or "")
    score += sum(1 for w in set(re.findall(r"[a-z]{5,}", jd.lower())) if re.search(rf"\b{w}", text))
    return score


def rank_candidates(conn, people, hours: float, due: date, cal: Calendar, text: str = "",
                    today: date | None = None, exclude: int | None = None, prefer: str | None = None) -> list[dict]:
    """People sorted for allocation: those who fit first, then best job match, then most free time.
    `prefer` (e.g. the person the email pointed at) wins ties among those who fit."""
    out = []
    for p in people:
        email = _field(p, "email")
        a = availability(conn, email, hours, due, cal, today, exclude)
        out.append(dict(person=p, email=email, avail=a, score=fit_score(p, text)))
    out.sort(key=lambda c: (not c["avail"].fits, c["email"] != prefer, -c["score"], -c["avail"].free))
    return out


def recommend(cands: list[dict]) -> dict | None:
    """Best candidate who fits, or None if nobody has room."""
    return next((c for c in cands if c["avail"].fits), None)

