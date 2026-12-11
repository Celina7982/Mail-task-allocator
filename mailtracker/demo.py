"""Offline demonstration data using fictional identities and .test addresses."""
from __future__ import annotations

import random
import re
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid, getaddresses


DEMO_DOMAIN = "northstar.demo.test"

# The recipient index maps to the matching order in staff.example.yaml:
# executive, operations manager, site supervisor, coordinator, finance manager,
# accountant, client liaison, and systems administrator.
SAMPLES = [
    (0, "dispatch@sample-supply.demo.test", 1, None,
     "Delivery window for the sample depot",
     "Northstar Demo Logistics has a fictional delivery booked for Thursday. "
     "Please confirm the loading window and update the depot plan."),
    (0, "alex@northstar.demo.test", 2, None,
     "Prepare the sample site inspection",
     "Please review the inventory and safety checklist at the demo site by Friday."),
    (1, "casey@northstar.demo.test", 1, None,
     "Re: Prepare the sample site inspection",
     "The fictional site checklist is complete. I recorded the remaining stock "
     "for the operations team to review."),
    (1, "orders@maple-client.demo.test", 6, None,
     "Request for a sample service quotation",
     "Could you prepare a quotation for the fictional Maple Client service "
     "package by next Wednesday? Please include the delivery estimate."),
    (2, "emery@northstar.demo.test", 5, None,
     "Review the example supplier statement",
     "Please reconcile the sample supplier statement and note any differences "
     "before the monthly review."),
    (2, "billing@sample-supply.demo.test", 4, None,
     "Example invoice reference",
     "The fictional Sample Supply invoice is attached in this demonstration. "
     "Please confirm its reference before the review."),
    (3, "blair@northstar.demo.test", 3, 2,
     "Coordinate the demo delivery plan",
     "Please confirm the sample delivery slot with the coordinator and update "
     "the operations schedule by Tuesday."),
    (3, "drew@northstar.demo.test", 7, None,
     "Verify the fictional account reset request",
     "A demo user requested an account reset. Follow the normal identity "
     "verification process before any access change."),
    (4, "client-care@maple-client.demo.test", 6, None,
     "Sample client delivery update",
     "Please send the fictional client an updated delivery estimate and record "
     "the agreed follow-up date."),
    (5, "bulletin@sample-news.demo.test", 6, None,
     "Example industry bulletin",
     "This is a fictional informational bulletin. No response or follow-up is requested."),
    (6, "harper@northstar.demo.test", 7, None,
     "Prepare the demo access checklist",
     "Please review the fictional access checklist and document the approved "
     "steps for the team."),
    (0, "service@maple-client.demo.test", 3, None,
     "Sample service request and delivery notes",
     "The fictional client requests a site visit and a revised delivery note. "
     "Please coordinate both items and confirm the proposed dates."),
]


def require_test_addresses(addresses) -> None:
    values = list(addresses)
    if not values:
        raise ValueError("Demo data requires synthetic .test email addresses")
    for value in values:
        if not isinstance(value, str):
            raise ValueError("Demo data requires synthetic .test email addresses")
        candidate = value.strip()
        parsed = getaddresses([candidate])
        if (not candidate or candidate != value or len(parsed) != 1 or parsed[0][1] != candidate
                or candidate.count("@") != 1 or any(char in candidate for char in ",;<>\r\n\t ")):
            raise ValueError("Demo data requires synthetic .test email addresses")
        local, domain = candidate.rsplit("@", 1)
        labels = domain.lower().split(".")
        if (not re.fullmatch(r"[A-Za-z0-9._%+-]+", local) or len(labels) < 2 or labels[-1] != "test"
                or any(not label or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
                       for label in labels)):
            raise ValueError("Demo data requires synthetic .test email addresses")


def _sample_messages(staff_emails):
    if not staff_emails:
        raise ValueError("Demo data requires at least one synthetic staff address")
    require_test_addresses(staff_emails)
    messages = []
    for days_ago, sender, recipient_index, cc_index, subject, body in SAMPLES:
        recipient = staff_emails[min(recipient_index, len(staff_emails) - 1)]
        cc = staff_emails[min(cc_index, len(staff_emails) - 1)] if cc_index is not None else ""
        messages.append((days_ago, sender, recipient, cc, subject, body))
    return messages


def build_message(days_ago, sender, to, cc, subject, body, now, thread_of=None) -> bytes:
    """Build one in-memory synthetic RFC 5322 message; performs no network I/O."""
    require_test_addresses([sender, to, cc] if cc else [sender, to])
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = (sender, to, subject)
    if cc:
        msg["Cc"] = cc
    msg["Date"] = format_datetime((now - timedelta(days=days_ago, hours=random.randint(0, 6))).astimezone())
    msg["Message-ID"] = make_msgid(domain=DEMO_DOMAIN)
    if thread_of:
        msg["In-Reply-To"] = thread_of
        msg["References"] = thread_of
    msg.set_content(body)
    return bytes(msg)


def seed(pipeline, conn, staff_emails, now: datetime | None = None, history_weeks: int = 8) -> None:
    """Seed a demo database with fictional mail and synthetic task history."""
    require_test_addresses(staff_emails)
    random.seed(7)
    now = now or datetime.now().astimezone()
    workload = [
        (staff_emails[min(1, len(staff_emails) - 1)], "Review the demo delivery schedule", 4, 4),
        (staff_emails[min(5, len(staff_emails) - 1)], "Reconcile the sample supplier statement", 2, 6),
        (staff_emails[min(6, len(staff_emails) - 1)], "Prepare the fictional client quotation", 6, 3),
    ]
    with conn:
        for email, title, hours, days in workload:
            if conn.execute("SELECT 1 FROM staff WHERE email=?", (email,)).fetchone():
                conn.execute(
                    """INSERT INTO tasks(staff_email, title, priority, status, estimated_hours, created_at,
                       planned_start, due_date, due_source, due_reason, updated_at)
                       VALUES (?,?,'normal','in_progress',?,?,? ,?,'manual','synthetic demo work',?)""",
                    (email, title, hours, now.isoformat(sep=" ", timespec="seconds"), now.date().isoformat(),
                     (now.date() + timedelta(days=days)).isoformat(),
                     now.isoformat(sep=" ", timespec="seconds")),
                )

    sent_ids: dict[str, str] = {}
    for days_ago, sender, to, cc, subject, body in _sample_messages(staff_emails):
        root = sent_ids.get(subject[3:].strip()) if subject.lower().startswith("re:") else None
        raw = build_message(days_ago, sender, to, cc, subject, body, now, thread_of=root)
        from .mailparse import parse_message
        parsed = parse_message(raw)
        sent_ids[subject] = parsed.message_id
        pipeline.ingest(parsed)

    titles = [
        "Sample delivery coordination", "Demo client follow-up", "Example inventory review",
        "Synthetic statement reconciliation", "Fictional site checklist", "Sample service update",
        "Demo schedule preparation", "Example quotation review",
    ]
    priorities = ["low", "normal", "high", "urgent"]
    with conn:
        for email in staff_emails:
            for _ in range(random.randint(6, 16)):
                created = now - timedelta(days=random.randint(3, history_weeks * 7), hours=random.randint(0, 8))
                due = created + timedelta(days=random.randint(1, 7))
                took = timedelta(days=random.uniform(0.2, 8))
                done = created + took
                if done > now:
                    continue
                conn.execute(
                    """INSERT INTO tasks(staff_email, title, priority, status, estimated_hours, created_at,
                       planned_start, due_date, due_source, due_reason, completed_at, updated_at)
                       VALUES (?,?,?,'done',?,?,?,?,'default','synthetic demo history',?,?)""",
                    (email, random.choice(titles), random.choice(priorities), random.randint(1, 4),
                     created.isoformat(sep=" ", timespec="seconds"), created.date().isoformat(),
                     due.date().isoformat(), done.isoformat(sep=" ", timespec="seconds"),
                     done.isoformat(sep=" ", timespec="seconds")),
                )
