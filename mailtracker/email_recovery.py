"""Serialization and reconstruction of durable email metadata."""

import json
from datetime import datetime

from .mailparse import ParsedEmail


RECOVERY_VERSION = 1


class EmailRecoveryError(ValueError):
    """Controlled recovery failure without private email content."""


def _validate_strings(value):
    if not isinstance(value, list):
        raise EmailRecoveryError(
            "Invalid recovery metadata"
        )

    if not all(isinstance(item, str) for item in value):
        raise EmailRecoveryError(
            "Invalid recovery metadata"
        )

    return value


def _encode_strings(value):
    return json.dumps(
        _validate_strings(value),
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _decode_strings(value):
    if not isinstance(value, str):
        raise EmailRecoveryError(
            "Missing recovery metadata"
        )

    try:
        decoded = json.loads(value)
    except (ValueError, TypeError):
        raise EmailRecoveryError(
            "Invalid recovery metadata"
        ) from None

    return _validate_strings(decoded)


def _required_text(row, name):
    value = row[name]

    if not isinstance(value, str):
        raise EmailRecoveryError(
            "Incomplete stored email"
        )

    return value


def serialize_metadata(mail: ParsedEmail) -> dict:
    """Return the additional fields required for durable recovery."""

    if not isinstance(mail.is_automated, bool):
        raise EmailRecoveryError(
            "Invalid automated email indicator"
        )

    return {
        "to_json": _encode_strings(mail.to),
        "cc_json": _encode_strings(mail.cc),
        "delivered_to_json": _encode_strings(
            mail.delivered_to
        ),
        "attachments_json": _encode_strings(
            mail.attachments
        ),
        "is_automated": int(mail.is_automated),
        "recovery_version": RECOVERY_VERSION,
    }


def reconstruct_email(row) -> ParsedEmail:
    """Rebuild a parsed email from a complete stored recovery record."""

    try:
        if row["recovery_version"] != RECOVERY_VERSION:
            raise EmailRecoveryError(
                "Unsupported or incomplete recovery version"
            )

        automated = row["is_automated"]

        if type(automated) is not int or automated not in (0, 1):
            raise EmailRecoveryError(
                "Invalid automated email indicator"
            )

        message_id = _required_text(row, "message_id")
        thread_id = _required_text(row, "thread_id")

        if not message_id.strip() or not thread_id.strip():
            raise EmailRecoveryError(
                "Missing email identity"
            )

        received_at = datetime.fromisoformat(
            _required_text(row, "received_at")
        )

        return ParsedEmail(
            message_id=message_id,
            thread_id=thread_id,
            sender=_required_text(row, "sender"),
            sender_name=_required_text(row, "sender_name"),
            to=_decode_strings(row["to_json"]),
            cc=_decode_strings(row["cc_json"]),
            delivered_to=_decode_strings(
                row["delivered_to_json"]
            ),
            subject=_required_text(row, "subject"),
            received_at=received_at,
            body=_required_text(row, "body"),
            is_automated=bool(automated),
            attachments=_decode_strings(
                row["attachments_json"]
            ),
        )

    except EmailRecoveryError:
        raise

    except (KeyError, IndexError, ValueError, TypeError):
        raise EmailRecoveryError(
            "Invalid or incomplete stored email"
        ) from None
