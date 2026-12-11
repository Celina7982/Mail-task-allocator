"""Turns raw RFC 822 bytes into a ParsedEmail."""
from __future__ import annotations

import email
import email.policy
import hashlib
import html
import re
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import getaddresses, parseaddr, parsedate_to_datetime

# Headers that reveal who a message was really delivered to when it lands in a catch-all.
DELIVERY_HEADERS = ("Delivered-To", "X-Original-To", "X-Forwarded-To", "Envelope-To", "X-Envelope-To")
MAX_BODY = 20_000


@dataclass
class ParsedEmail:
    message_id: str
    thread_id: str
    sender: str
    sender_name: str
    to: list[str]
    cc: list[str]
    delivered_to: list[str]
    subject: str
    received_at: datetime
    body: str
    is_automated: bool = False
    attachments: list[str] = field(default_factory=list)

    @property
    def all_recipients(self) -> list[str]:
        out: list[str] = []
        for a in [*self.to, *self.cc, *self.delivered_to]:
            if a not in out:
                out.append(a)
        return out


def _addrs(values) -> list[str]:
    return [a.strip().lower() for _, a in getaddresses([str(v) for v in values if v]) if "@" in a]


def _html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style).*?</\1>", " ", markup)
    markup = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", markup)
    text = html.unescape(re.sub(r"<[^>]+>", " ", markup))
    return re.sub(r"[ \t]+", " ", text)


def _strip_quoted(text: str) -> str:
    """Drop the quoted history of replies so only the new part is analysed."""
    cut = re.split(
        r"(?im)^\s*(?:On .{5,120}wrote:|-{2,}\s*Original Message\s*-{2,}|From:\s.+\n(?:Sent|Date):\s)",
        text, maxsplit=1)
    lines = [ln for ln in cut[0].splitlines() if not ln.lstrip().startswith(">")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def parse_message(raw: bytes) -> ParsedEmail:
    msg = email.message_from_bytes(raw, policy=email.policy.default)

    plain, markup, attachments = [], [], []
    for part in msg.walk():
        if part.is_multipart():
            continue
        if part.get_content_disposition() == "attachment":
            attachments.append(part.get_filename() or "attachment")
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except (LookupError, ValueError):
            content = part.get_payload(decode=True).decode("utf-8", "replace")
        if ctype == "text/plain":
            plain.append(content)
        elif ctype == "text/html":
            markup.append(content)
    body = "\n".join(plain) if plain else _html_to_text("\n".join(markup))
    body = _strip_quoted(body)[:MAX_BODY]

    name, sender = parseaddr(str(msg.get("From", "")))
    subject = str(msg.get("Subject", "")).strip()
    try:
        received = parsedate_to_datetime(str(msg["Date"])) if msg["Date"] else datetime.now()
        received = received.astimezone().replace(tzinfo=None) if received.tzinfo else received
    except (TypeError, ValueError):
        received = datetime.now()

    message_id = str(msg.get("Message-ID", "")).strip()
    if not message_id:
        digest = hashlib.sha256(raw).hexdigest()[:32]
        message_id = f"<generated-{digest}@mailtracker>"
    refs = str(msg.get("References", "")).split()
    in_reply_to = str(msg.get("In-Reply-To", "")).strip()
    thread_id = refs[0] if refs else (in_reply_to or message_id)

    automated = bool(
        msg.get("List-Unsubscribe") or msg.get("List-Id")
        or str(msg.get("Auto-Submitted", "no")).lower() not in ("no", "")
        or str(msg.get("Precedence", "")).lower() in ("bulk", "list", "junk")
        or re.search(r"(?i)^(no-?reply|do-?not-?reply|mailer-daemon|postmaster|notifications?)@", sender or "")
    )

    return ParsedEmail(
        message_id=message_id,
        thread_id=thread_id,
        sender=(sender or "").lower(),
        sender_name=name,
        to=_addrs(msg.get_all("To", [])),
        cc=_addrs(msg.get_all("Cc", [])),
        delivered_to=_addrs([v for h in DELIVERY_HEADERS for v in msg.get_all(h, [])]),
        subject=subject,
        received_at=received,
        body=body,
        is_automated=automated,
        attachments=attachments,
    )
