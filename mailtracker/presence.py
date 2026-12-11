"""Out-of-office sync: reads each person's Outlook automatic-reply setting and records it as leave.

Needs the Microsoft Graph application permission MailboxSettings.Read. Read-only.
"""
from __future__ import annotations

import logging
from datetime import date, datetime

import httpx

from . import db
from .sources import GRAPH, graph_app_token

log = logging.getLogger(__name__)


def _to_date(value: dict | None) -> date | None:
    if not value or not value.get("dateTime"):
        return None
    return datetime.fromisoformat(value["dateTime"][:19]).date()


def sync_out_of_office(conn, gcfg: dict, mailboxes: list[str], today: date | None = None,
                       transport: httpx.BaseTransport | None = None) -> dict:
    """Replace each person's 'outlook' leave rows with their current automatic-reply window.
    Returns {"away": [...], "skipped": [...]}."""
    today = today or date.today()
    away, skipped = [], []
    with httpx.Client(timeout=30, transport=transport) as http:
        http.headers["Authorization"] = f"Bearer {graph_app_token(http, gcfg)}"
        for m in mailboxes:
            try:
                r = http.get(f"{GRAPH}/users/{m}/mailboxSettings/automaticRepliesSetting")
                if r.status_code in (403, 404):
                    skipped.append(m)
                    continue
                r.raise_for_status()
                st = r.json()
            except httpx.HTTPError as exc:
                log.warning("out-of-office check failed for %s: %s", m, exc)
                skipped.append(m)
                continue
            status = (st.get("status") or "disabled").lower()
            start = end = None
            if status == "alwaysenabled":
                start, end = today, None
            elif status == "scheduled":
                start, end = _to_date(st.get("scheduledStartDateTime")), _to_date(st.get("scheduledEndDateTime"))
                if end and end < today:
                    start = end = None
            with conn:
                conn.execute("DELETE FROM leave WHERE staff_email=? AND source='outlook'", (m,))
                if start:
                    conn.execute("INSERT INTO leave(staff_email, start_date, end_date, reason, source, created_by, "
                                 "created_at) VALUES (?,?,?,?, 'outlook', 'outlook', ?)",
                                 (m, start.isoformat(), end.isoformat() if end else None,
                                  "Out of office (Outlook automatic reply)", db.now()))
                    away.append(m)
    if skipped:
        log.info("out-of-office: no access to %d mailbox(es) (MailboxSettings.Read not granted?)", len(skipped))
    return {"away": away, "skipped": skipped}
