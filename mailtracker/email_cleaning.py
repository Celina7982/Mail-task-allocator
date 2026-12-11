"""Conservative email content cleaning for task analysis."""

from __future__ import annotations

import re


# Recognised legal disclaimer sentences.
# Match specific boilerplate rather than generic work-related words.
_DISCLAIMER_PATTERNS = (
    re.compile(
        r"\bif you have received this email in error,\s*"
        r"please immediately notify us by email or telephone[.!]?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bif you have received this (?:email|message) in error,\s*"
        r"please notify the sender immediately[.!]?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bthis (?:email|message) and any attachments "
        r"are confidential[.!]?",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bplease consider the environment before printing "
        r"this email[.!]?",
        re.IGNORECASE,
    ),
)


# Recognised signature lines.
_SIGNATURE_LINE = re.compile(
    r"^\s*(?:"
    r"kind regards|best regards|warm regards|"
    r"regards|many thanks|yours sincerely|"
    r"yours faithfully|sent from my iphone|"
    r"sent from my android|"
    r"sent from outlook for android|"
    r"sent from outlook for ios"
    r")\s*[,!.]?\s*$",
    re.IGNORECASE,
)


# Recognised signature contact information.
_CONTACT_LINE = re.compile(
    r"^\s*(?:"
    r"(?:tel(?:ephone)?|phone|mobile|cell|fax)\s*:"
    r"\s*\+?[\d(][\d\s().-]{5,25}"
    r"|(?:email|e-mail)\s*:"
    r"\s*[\w.+-]+@[\w.-]+\.[a-z]{2,}"
    r"|(?:website|web)\s*:"
    r"\s*(?:https?://|www\.)[^\s]+"
    r")\s*$",
    re.IGNORECASE,
)


def clean_email_body(text: str) -> str:
    """Return a cleaned analysis copy without changing the input."""

    if not text:
        return ""

    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")

    # Remove recognised disclaimer sentences only.
    # Do not discard everything following a disclaimer.
    for pattern in _DISCLAIMER_PATTERNS:
        cleaned = pattern.sub("", cleaned)

    lines = cleaned.splitlines()
    retained = []

    for line in lines:
        # Remove recognised standalone signature lines.
        if _SIGNATURE_LINE.fullmatch(line):
            continue

        # Preserve all other content for further analysis.
        retained.append(line)

    # Remove trailing labelled contact details conservatively.
    while retained:
        last = retained[-1].strip()

        if not last or _CONTACT_LINE.fullmatch(last):
            retained.pop()
        else:
            break

    cleaned = "\n".join(retained)

    # Normalise excessive blank lines.
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)

    return cleaned.strip()
