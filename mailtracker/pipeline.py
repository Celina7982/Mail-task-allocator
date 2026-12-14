"""Ingest one email: store it, classify it, create tasks, close finished ones."""
from __future__ import annotations

import logging
import hashlib
import json
import math
import sqlite3
from datetime import date, datetime, timedelta

from . import db
from .classifier import (
    Classification,
    Directory,
    PRIORITIES,
    eligible_for_automatic_assignment,
)
from .classifier import AIClassificationError
from .recovery_eligibility import evaluate_eligibility
from .processing_reservations import (
    acquire_reservation,
    owns_reservation,
    release_reservation_in_transaction,
)
from .reservation_renewal import ReservationRenewal
from .email_recovery import (
    EmailRecoveryError,
    serialize_metadata,
    reconstruct_email,
)
from .recovery_policy import (
    decide_failure,
    utc_now,
    utc_timestamp,
)
from .mailparse import ParsedEmail, parse_message
from .capacity import availability
from .scheduling import Calendar, allocate, extract_deadline

MAX_QUARANTINE_ITEM_BYTES = 5 * 1024 * 1024
MAX_QUARANTINE_TOTAL_BYTES = 250 * 1024 * 1024
QUARANTINE_RAW_RETENTION_DAYS = 7
GRAPH_CLASSIFICATION_BATCH = 50


class AssignmentValidationError(ValueError):
    """Task ownership could not be confirmed under current allocation rules."""

log = logging.getLogger(__name__)


class ProcessingDeferredError(RuntimeError):
    """Stored email is not currently eligible for processing."""

    def __init__(self, reason: str, next_retry_at: str | None = None):
        self.reason = reason
        self.next_retry_at = next_retry_at
        super().__init__(
            f"Email processing deferred: {reason}"
        )


class Pipeline:
    def __init__(self, conn: sqlite3.Connection, cfg: dict, directory: Directory, classifier):
        self.conn = conn
        self.cfg = cfg
        self.dir = directory
        self.classifier = classifier
        sch = cfg["scheduling"]
        self.cal = Calendar(sch["workdays"], sch.get("holidays", []), sch["workday_hours"])
        self.turnaround = sch["default_turnaround_days"]
        self.default_hours = float(sch.get("default_estimated_hours", 2))
        self.routing_mode = cfg.get("routing", {}).get("mode", "manager")
        self._recovery_retry_first = False

    def reload(self, directory: Directory, classifier) -> None:
        """Swap in a new staff directory after an organogram import."""
        self.dir, self.classifier = directory, classifier

    def route(self, assignee: str, sender: str = "", *, hours: float = 2, due: date | None = None,
              text: str = "", today: date | None = None) -> tuple[str, str | None, str]:
        """Who owns a new task. Returns (owner, suggested_member, note).

        - "manager" mode: work lands with the assignee's manager, flagged for allocation, with a
          original suitable employee retained as the suggested worker.
        - Either mode: if the assignee has no free time before the due date, it goes to their
          manager to allocate rather than piling onto someone who is full.
        - Managers and admins keep work routed to themselves, and work that a manager in the
          person's reporting line (or an admin) sent them directly stays with them.
        """
        person = self.dir.by_email.get(assignee)
        if not eligible_for_automatic_assignment(person):
            raise AssignmentValidationError("Ineligible automatic task assignee")

        self._require_active_staff(assignee)

        if not person.manager or person.role == "admin":
            return assignee, None, ""
        due = due or self.cal.add_workdays((today or date.today()), 5)
        mine = availability(self.conn, assignee, hours, due, self.cal, today)
        if person.role != "staff" and not mine.away_until:
            return assignee, None, ""          # managers keep their own work unless they're away
        boss = self.dir.resolve(sender)
        if mine.fits and boss and (boss.role == "admin" or boss.email in self.chain_of(assignee)):
            return assignee, None, ""
        if self.routing_mode != "manager" and mine.fits:
            return assignee, None, ""

        manager = person.manager
        manager_person = self.dir.by_email.get(manager)

        if (
            manager_person is None
            or not manager_person.active
            or manager_person.role not in ("manager", "admin")
            or not eligible_for_automatic_assignment(manager_person)
        ):
            raise AssignmentValidationError("No eligible manager for task allocation")

        self._require_active_staff(manager)

        name = person.name.split()[0]

        if mine.fits:
            return manager, assignee, (
                f"{name} has {mine.free:g}h free before the due date"
            )

        reason = (
            f"{name} is on leave until {mine.away_until:%a %d %b}"
            if mine.away_until else
            f"{name} is fully booked before the due date "
            f"({mine.free:g}h free, needs {hours:g}h)"
        )

        note = (
            f"{reason}; manager must confirm a suitable allocation. "
            "No alternative employee automatically recommended."
        )

        if mine.next_fit:
            note += f"; {name} is free by {mine.next_fit:%a %d %b}"

        # In manager-routing mode, provide an available same-team person only
        # as a suggestion. Ownership remains with the manager for confirmation.
        if self.routing_mode == "manager":
            teammates = []
            for teammate in self.dir.staff:
                if (
                    teammate.email == assignee
                    or teammate.manager != manager
                    or not eligible_for_automatic_assignment(teammate)
                ):
                    continue
                active_row = self.conn.execute(
                    "SELECT active FROM staff WHERE email=?",
                    (teammate.email,),
                ).fetchone()
                if active_row is not None and active_row["active"] == 1:
                    teammates.append(teammate)
            teammate = self.dir.best_match(text, teammates)
            if teammate is not None:
                teammate_load = availability(
                    self.conn, teammate.email, hours, due, self.cal, today
                )
                if teammate_load.fits:
                    note += (
                        f"; suggested {teammate.name.split()[0]} has "
                        f"{teammate_load.free:g}h free before the due date; "
                        "manager must confirm the suggested allocation"
                    )
                    return manager, teammate.email, note

        return manager, assignee, note

    def _require_active_staff(self, email: str) -> None:
        row = self.conn.execute(
            "SELECT active FROM staff WHERE email=?",
            (email,),
        ).fetchone()

        if row is None or row["active"] != 1:
            raise AssignmentValidationError("Automatic assignment requires active staff")

    def chain_of(self, email: str) -> list[str]:
        """Managers above `email`, nearest first."""
        out, cur = [], self.dir.by_email.get(email)
        while cur and cur.manager and cur.manager not in out:
            out.append(cur.manager)
            cur = self.dir.by_email.get(cur.manager)
        return out

    def ingest_raw(self, raw: bytes) -> list[int]:
        return self.ingest(parse_message(raw))

    def ingest(self, mail: ParsedEmail) -> list[int]:
        """Store an email and process it using its durable database identity."""
        email_id = self.store_email(mail)
        return self.process_stored_email(email_id)

    def store_raw(self, raw: bytes) -> int:
        """Persist a raw email without invoking classification."""
        return self.store_email(parse_message(raw))

    def store_email(self, mail: ParsedEmail) -> int:
        """Commit recovery metadata and return the durable email identity."""
        if self.conn.in_transaction:
            raise RuntimeError(
                "store_email cannot commit an active caller transaction; "
                "use store_email_in_transaction"
            )

        with self.conn:
            # Connection context managers do not begin a transaction until a
            # write occurs. Start it explicitly so the shared helper can verify
            # that its caller owns an active transaction.
            self.conn.execute("BEGIN")
            return self.store_email_in_transaction(mail)

    def store_email_in_transaction(self, mail: ParsedEmail) -> int:
        """Store email recovery data inside an active caller-owned transaction.

        This helper never begins, commits, or rolls back a transaction.
        """
        if not self.conn.in_transaction:
            raise RuntimeError(
                "store_email_in_transaction requires an active caller transaction"
            )

        stored = self.conn.execute(
            "SELECT * FROM emails WHERE message_id=?",
            (mail.message_id,),
        ).fetchone()

        if stored is not None:
            if stored["processed_at"] and not stored["error"]:
                return stored["id"]

        metadata = serialize_metadata(mail)

        values = (
            mail.thread_id,
            mail.sender,
            mail.sender_name,
            ", ".join(mail.all_recipients),
            mail.subject,
            mail.received_at.isoformat(sep=" "),
            mail.body,
            metadata["to_json"],
            metadata["cc_json"],
            metadata["delivered_to_json"],
            metadata["attachments_json"],
            metadata["is_automated"],
            metadata["recovery_version"],
        )

        self.conn.execute(
            """INSERT INTO emails(
                message_id, thread_id, sender, sender_name,
                recipients, subject, received_at, body,
                to_json, cc_json, delivered_to_json,
                attachments_json, is_automated,
                recovery_version, recovery_state
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'PENDING')
            ON CONFLICT(message_id) DO NOTHING""",
            (mail.message_id, *values),
        )

        # Upgrade incomplete legacy records only when the
        # original email has been retrieved again.
        self.conn.execute(
            """UPDATE emails SET
                thread_id=?, sender=?, sender_name=?,
                recipients=?, subject=?, received_at=?,
                body=?, to_json=?, cc_json=?,
                delivered_to_json=?, attachments_json=?,
                is_automated=?, recovery_version=?,
                recovery_state='PENDING',
                processed_at=NULL
            WHERE message_id=?
                AND recovery_version=0
                AND (processed_at IS NULL OR error IS NOT NULL)""",
            (*values, mail.message_id),
        )

        stored = self.conn.execute(
            "SELECT id FROM emails WHERE message_id=?",
            (mail.message_id,),
        ).fetchone()

        if stored is None:
            raise RuntimeError("Stored email record unavailable")

        return stored["id"]

    def expire_graph_quarantine_raw(self) -> int:
        """Apply the approved development-only raw MIME retention window."""
        if self.cfg.get("environment") != "development":
            return 0
        if self.conn.in_transaction:
            raise RuntimeError("Quarantine retention requires an idle connection")
        now = db.now()
        expired_before = (datetime.now() - timedelta(days=QUARANTINE_RAW_RETENTION_DAYS)).isoformat(sep=" ")
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            expired_rows = self.conn.execute(
                "SELECT id FROM email_quarantine WHERE raw_mime IS NOT NULL AND first_seen_at<?",
                (expired_before,),
            ).fetchall()
            for expired in expired_rows:
                self.conn.execute(
                    "INSERT INTO quarantine_events(quarantine_id,actor_kind,action,occurred_at,reason_code) "
                    "VALUES(?,'SYSTEM','RAW_EXPIRED',?,'CONTENT_UNAVAILABLE')",
                    (expired["id"], now),
                )
            if expired_rows:
                self.conn.execute(
                    "UPDATE email_quarantine SET raw_mime=NULL,raw_sha256=NULL,raw_size=NULL "
                    "WHERE raw_mime IS NOT NULL AND first_seen_at<?",
                    (expired_before,),
                )
            self.conn.commit()
            return len(expired_rows)
        except BaseException:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def store_graph_delta_page(self, page) -> list[int]:
        """Atomically store one Graph page and advance its tenant cursor.

        Graph retrieval happens before this call. All durable source dispositions,
        email storage, quarantine records, audit events, and cursor CAS share this
        caller-owned page transaction.
        """
        from .graph_delta_cursor import (
            CursorConflictError,
            CursorKind,
            compare_and_swap_tenant_cursor_in_transaction,
            load_tenant_cursor_state,
        )

        if self.conn.in_transaction:
            raise RuntimeError("Graph page storage requires an idle connection")
        stored_ids: list[int] = []
        now = db.now()
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            state = load_tenant_cursor_state(
                self.conn, page.tenant_id, page.mailbox, page.folder
            )
            if (state is None or state.revision != page.expected_revision
                    or state.cursor_url != page.request_url
                    or state.initial_cutoff_utc != page.initial_cutoff_utc):
                raise CursorConflictError("Stale Graph delta page")

            for item in page.items:
                source = self.conn.execute(
                    "SELECT id,status,email_id,quarantine_id FROM source_messages "
                    "WHERE tenant=? AND mailbox=? AND folder=? AND graph_item_id=?",
                    (page.tenant_id, page.mailbox, page.folder, item.graph_item_id),
                ).fetchone()
                if item.removed:
                    if source is None:
                        self.conn.execute(
                            "INSERT INTO source_messages(tenant,mailbox,folder,graph_item_id,"
                            "internet_message_id,status,observed_at,updated_at,removed_at) "
                            "VALUES(?,?,?,?,?,'TOMBSTONED',?,?,?)",
                            (page.tenant_id, page.mailbox, page.folder, item.graph_item_id,
                             item.internet_message_id, now, now, now),
                        )
                    elif source["status"] != "TOMBSTONED":
                        self.conn.execute(
                            "UPDATE source_messages SET status='TOMBSTONED',quarantine_id=NULL,"
                            "updated_at=?,removed_at=? WHERE id=?",
                            (now, now, source["id"]),
                        )
                    continue
                # A previously committed source identity is idempotent across
                # page replay and full resynchronization.
                if source is not None:
                    continue
                if item.before_cutoff:
                    self.conn.execute(
                        "INSERT INTO source_messages(tenant,mailbox,folder,graph_item_id,"
                        "internet_message_id,status,observed_at,updated_at) "
                        "VALUES(?,?,?,?,?,'IGNORED',?,?)",
                        (page.tenant_id, page.mailbox, page.folder, item.graph_item_id,
                         item.internet_message_id, now, now),
                    )
                    continue

                error_code = item.error_code
                mail = None
                if error_code is None:
                    if item.raw_mime is None:
                        error_code = "SOURCE_ITEM_UNAVAILABLE"
                    elif len(item.raw_mime) > MAX_QUARANTINE_ITEM_BYTES:
                        error_code = "SOURCE_PAYLOAD_TOO_LARGE"
                    else:
                        try:
                            mail = parse_message(item.raw_mime)
                            if (item.internet_message_id
                                    and mail.message_id.startswith("<generated-")
                                    and mail.message_id.endswith("@mailtracker>")):
                                mail.message_id = item.internet_message_id
                            serialize_metadata(mail)
                        except EmailRecoveryError:
                            error_code = "RECOVERY_METADATA_INVALID"
                        except Exception:
                            error_code = "MIME_PARSE_FAILED"

                if error_code is None and mail is not None:
                    try:
                        self._preserve_graph_message_id_collision(mail)
                        email_id = self.store_email_in_transaction(mail)
                    except EmailRecoveryError:
                        error_code = "RECOVERY_METADATA_INVALID"
                    else:
                        self.conn.execute(
                            "INSERT INTO source_messages(tenant,mailbox,folder,graph_item_id,"
                            "internet_message_id,email_id,status,observed_at,updated_at) "
                            "VALUES(?,?,?,?,?,?,'STORED',?,?)",
                            (page.tenant_id, page.mailbox, page.folder, item.graph_item_id,
                             item.internet_message_id, email_id, now, now),
                        )
                        stored_ids.append(email_id)
                        continue

                if error_code not in {
                    "MIME_PARSE_FAILED", "RECOVERY_METADATA_INVALID",
                    "RECOVERY_VERSION_UNSUPPORTED", "SOURCE_ITEM_UNAVAILABLE",
                    "SOURCE_ITEM_FORBIDDEN", "SOURCE_PAYLOAD_TOO_LARGE",
                    "RAW_QUOTA_EXCEEDED", "SOURCE_IDENTITY_INVALID",
                }:
                    raise RuntimeError("Graph message has no safe durable disposition")
                raw_mime = item.raw_mime
                if raw_mime is not None and len(raw_mime) > MAX_QUARANTINE_ITEM_BYTES:
                    raw_mime = None
                if self.cfg.get("environment") != "development":
                    # Production raw MIME retention requires an approved
                    # encryption and retention control; none is configured here.
                    raw_mime = None
                if raw_mime is not None:
                    retained = self.conn.execute(
                        "SELECT COALESCE(SUM(raw_size),0) FROM email_quarantine "
                        "WHERE raw_mime IS NOT NULL"
                    ).fetchone()[0]
                    if retained + len(raw_mime) > MAX_QUARANTINE_TOTAL_BYTES:
                        raw_mime = None
                        error_code = "RAW_QUOTA_EXCEEDED"
                raw_hash = hashlib.sha256(raw_mime).hexdigest() if raw_mime is not None else None
                raw_size = len(raw_mime) if raw_mime is not None else None
                self.conn.execute(
                    "INSERT INTO email_quarantine(tenant,mailbox,folder,graph_item_id,"
                    "internet_message_id,error_code,first_seen_at,last_seen_at,raw_mime,raw_sha256,raw_size) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(tenant,mailbox,folder,graph_item_id) "
                    "DO UPDATE SET occurrence_count=occurrence_count+1,last_seen_at=excluded.last_seen_at",
                    (page.tenant_id, page.mailbox, page.folder, item.graph_item_id,
                     item.internet_message_id, error_code, now, now, raw_mime, raw_hash, raw_size),
                )
                quarantine = self.conn.execute(
                    "SELECT id FROM email_quarantine WHERE tenant=? AND mailbox=? AND folder=? "
                    "AND graph_item_id=?",
                    (page.tenant_id, page.mailbox, page.folder, item.graph_item_id),
                ).fetchone()
                if quarantine is None:
                    raise RuntimeError("Quarantine record was not stored")
                if source is None:
                    self.conn.execute(
                        "INSERT INTO source_messages(tenant,mailbox,folder,graph_item_id,"
                        "internet_message_id,quarantine_id,status,observed_at,updated_at) "
                        "VALUES(?,?,?,?,?,?,'QUARANTINED',?,?)",
                        (page.tenant_id, page.mailbox, page.folder, item.graph_item_id,
                         item.internet_message_id, quarantine["id"], now, now),
                    )
                self.conn.execute(
                    "INSERT INTO quarantine_events(quarantine_id,actor_kind,action,occurred_at,reason_code) "
                    "SELECT ?, 'SYSTEM','CREATED',?,? WHERE NOT EXISTS ("
                    "SELECT 1 FROM quarantine_events WHERE quarantine_id=? AND action='CREATED')",
                    (quarantine["id"], now, error_code, quarantine["id"]),
                )

            compare_and_swap_tenant_cursor_in_transaction(
                self.conn, page.tenant_id, page.mailbox, page.folder,
                expected_revision=page.expected_revision,
                new_state=CursorKind(page.state_kind),
                cursor_url=page.next_url,
            )
            self.conn.commit()
            return stored_ids
        except BaseException:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise

    def _preserve_graph_message_id_collision(self, mail: ParsedEmail) -> None:
        """Preserve content-conflicting messages that reuse an Internet Message-ID."""
        from .email_recovery import RECOVERY_VERSION

        original_id = mail.message_id
        metadata = serialize_metadata(mail)
        rows = self.conn.execute(
            "SELECT DISTINCT emails.* FROM emails LEFT JOIN source_messages "
            "ON source_messages.email_id=emails.id "
            "WHERE emails.message_id=? OR source_messages.internet_message_id=?",
            (original_id, original_id),
        ).fetchall()
        if not rows:
            return

        incoming_core = (
            mail.thread_id, mail.sender, mail.sender_name, mail.subject,
            mail.received_at.isoformat(sep=" "), mail.body,
        )
        incoming_full = incoming_core + (
            metadata["to_json"], metadata["cc_json"], metadata["attachments_json"],
            metadata["is_automated"],
        )
        for row in rows:
            stored_core = (
                row["thread_id"], row["sender"], row["sender_name"], row["subject"],
                row["received_at"], row["body"],
            )
            if stored_core != incoming_core:
                continue
            if row["recovery_version"] != RECOVERY_VERSION:
                # Preserve legacy metadata upgrades when available original fields match.
                mail.message_id = row["message_id"]
                return
            stored_full = stored_core + (
                row["to_json"], row["cc_json"], row["attachments_json"], row["is_automated"],
            )
            if stored_full == incoming_full:
                mail.message_id = row["message_id"]
                return

        signature = "\0".join(str(value) for value in incoming_full)
        digest = hashlib.sha256((original_id + "\0" + signature).encode("utf-8")).hexdigest()
        mail.message_id = f"<graph-collision-{digest}@mailtracker>"

    def process_due_stored_emails(self, limit: int = GRAPH_CLASSIFICATION_BATCH) -> int:
        """Run a bounded recovery sweep after durable ingestion, independent of Graph."""
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("Invalid recovery batch size")
        timestamp = utc_timestamp(utc_now())
        retry_first = self._recovery_retry_first
        self._recovery_retry_first = not retry_first
        retry_quota = (limit + 1) // 2 if retry_first else limit // 2
        pending_quota = limit - retry_quota

        def select_due(state: str, count: int, offset: int = 0):
            if count <= 0:
                return []
            state_condition = (
                "e.recovery_state='PENDING' AND e.next_retry_at IS NULL"
                if state == "PENDING" else
                "e.recovery_state='RETRY_WAIT' AND e.next_retry_at<=?"
            )
            params = [timestamp] if state == "RETRY_WAIT" else []
            params.extend((timestamp, count, offset))
            order = "e.next_retry_at,e.id" if state == "RETRY_WAIT" else "e.received_at,e.id"
            return self.conn.execute(
                "SELECT e.id FROM emails e WHERE e.processed_at IS NULL "
                "AND e.recovery_version=1 AND e.attempt_count BETWEEN 0 AND 2 AND "
                f"({state_condition}) AND NOT EXISTS ("
                "SELECT 1 FROM email_processing_reservations r "
                "WHERE r.email_id=e.id AND r.expires_at>?) "
                f"ORDER BY {order} LIMIT ? OFFSET ?",
                params,
            ).fetchall()

        pending = select_due("PENDING", pending_quota)
        retries = select_due("RETRY_WAIT", retry_quota)
        remaining = limit - len(pending) - len(retries)
        if remaining:
            more_pending = select_due("PENDING", remaining, len(pending))
            pending.extend(more_pending)
            remaining = limit - len(pending) - len(retries)
        if remaining:
            retries.extend(select_due("RETRY_WAIT", remaining, len(retries)))
        rows = [*pending, *retries]
        created = 0
        for row in rows:
            stop_event = getattr(self, "stop_event", None)
            if stop_event is not None and stop_event.is_set():
                break
            try:
                created += len(self.process_stored_email(row["id"]))
            except ProcessingDeferredError:
                continue
            except Exception:
                # The pipeline records safe retry/review state; one email must
                # not prevent subsequent due records from being attempted.
                health = getattr(self, "worker_health", None)
                if health is not None:
                    health.record_failure()
                log.warning("stored_email_processing_failed", extra={"event": "stored_email_processing_failed"})
        return created
    def process_stored_email(self, email_id: int) -> list[int]:
        """Process an eligible email under durable reservation ownership."""

        classifier = self.classifier

        decision = acquire_reservation(
            self.conn,
            email_id,
        )

        if not decision.acquired:
            if decision.reason == "ALREADY_COMPLETED":
                return []

            if decision.reason == "EMAIL_NOT_FOUND":
                raise ValueError("Stored email record not found")

            if decision.reason == "LEGACY_METADATA_REQUIRED":
                raise ValueError(
                    "Stored email requires original recovery metadata"
                )

            raise ProcessingDeferredError(
                decision.reason,
                decision.next_retry_at,
            )

        reservation = decision.reservation

        if reservation is None:
            raise RuntimeError("Reservation ownership unavailable")

        token = reservation.token
        attempt_started = reservation.reserved_at
        reconstructing = True

        try:
            renewal = ReservationRenewal(
                self.conn, email_id, token
            ).start()
        except Exception:
            raise ProcessingDeferredError(
                "RESERVATION_LOST"
            ) from None

        renewal_enabled = renewal.path is not None

        def stop_renewal_before_write() -> None:
            renewal.stop()
            renewal.join()
            status = renewal.status
            if renewal_enabled and (
                status.running
                or not status.stopped
                or status.lost_ownership
                or status.failed
            ):
                raise ProcessingDeferredError(
                    "RESERVATION_LOST"
                )

        try:
            stored = self.conn.execute(
                "SELECT * FROM emails WHERE id=?",
                (email_id,),
            ).fetchone()
            mail = reconstruct_email(stored)
            reconstructing = False
            result: Classification = classifier.classify(mail)
            created: list[int] = []
            # Renewals have a 600-second maximum lifetime. After stopping,
            # the last successful lease extension can remain valid for up to
            # 600 seconds; transactional token checks still govern all writes.
            stop_renewal_before_write()
            with self.conn:
                # Serialize completion, including the check, across competing pollers.
                # Classification stays outside the write transaction.
                self.conn.execute("BEGIN IMMEDIATE")
                if not owns_reservation(
                    self.conn, email_id, token, now=utc_now()
                ):
                    raise ProcessingDeferredError(
                        "RESERVATION_LOST"
                    )

                current = self.conn.execute(
                    "SELECT * FROM emails WHERE id=?",
                    (email_id,),
                ).fetchone()

                eligibility = evaluate_eligibility(
                    current, now=utc_now()
                )

                if not eligibility.eligible:
                    raise ProcessingDeferredError(
                        eligibility.reason,
                        eligibility.next_retry_at,
                    )
                if result.completes_thread_tasks:
                    self._complete_thread(mail)
                unresolved_drafts = list(result.unresolved) if result.actionable else []
                for draft in result.tasks if result.actionable else []:
                    try:
                        created.append(self._create_task(draft, mail, email_id))
                    except AssignmentValidationError:
                        # A changed/inactive directory or failed assignment safeguard
                        # converts only this item to review; other valid tasks survive.
                        draft.assignee = None
                        draft.unresolved_reason = (
                            "Assignment could not be validated under current staff and scheduling rules."
                        )
                        unresolved_drafts.append(draft)
                pending_reviews = []
                occurrences = {}
                for draft in unresolved_drafts:
                    canonical = json.dumps([draft.title.strip(), draft.description or "", draft.priority,
                                            draft.due_date.isoformat() if draft.due_date else "",
                                            draft.due_reason or "", draft.unresolved_reason],
                                           ensure_ascii=False, separators=(",", ":"))
                    base = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                    occurrence = occurrences.get(base, 0)
                    occurrences[base] = occurrence + 1
                    key = hashlib.sha256(f"{base}:{occurrence}".encode("ascii")).hexdigest()
                    cursor = self.conn.execute(
                        """INSERT INTO admin_task_reviews
                           (email_id,item_key,title,description,priority,due_date,due_reason,unresolved_reason,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(email_id,item_key) DO NOTHING""",
                        (email_id,key,draft.title.strip(),draft.description or "",draft.priority,
                         draft.due_date.isoformat() if draft.due_date else None,draft.due_reason or "",
                         draft.unresolved_reason or "Assignment requires administrator review.",db.now()))
                    if cursor.rowcount == 0:
                        existing = self.conn.execute(
                            """SELECT title,description,priority,due_date,due_reason,unresolved_reason
                               FROM admin_task_reviews WHERE email_id=? AND item_key=?""",
                            (email_id, key),
                        ).fetchone()
                        expected = (draft.title.strip(), draft.description or "", draft.priority,
                                    draft.due_date.isoformat() if draft.due_date else None,
                                    draft.due_reason or "",
                                    draft.unresolved_reason or "Assignment requires administrator review.")
                        if existing is None or tuple(existing) != expected:
                            raise RuntimeError("Conflicting administrator review identity")
                pending_reviews = self.conn.execute(
                    "SELECT 1 FROM admin_task_reviews WHERE email_id=? AND status='PENDING' LIMIT 1",
                    (email_id,)).fetchone()
                self.conn.execute(
                    "UPDATE emails SET processed_at=?, engine=?, actionable=?, "
                    "summary=?, error=NULL, recovery_state=?, "
                    "error_code=NULL, next_retry_at=NULL, last_attempt_at=? WHERE id=?",
                    (None if pending_reviews else db.now(), result.engine,
                     int(bool(created) or bool(unresolved_drafts)),
                     result.summary, "REVIEW_REQUIRED" if pending_reviews else "COMPLETED",
                     attempt_started, email_id))

                if not owns_reservation(
                    self.conn, email_id, token, now=utc_now()
                ):
                    raise ProcessingDeferredError(
                        "RESERVATION_LOST"
                    )

                if not release_reservation_in_transaction(
                    self.conn, email_id, token
                ):
                    raise ProcessingDeferredError(
                        "RESERVATION_LOST"
                    )

            return created

        except ProcessingDeferredError:
            # Deferral must not consume a processing attempt or
            # overwrite another worker's recovery state.
            raise

        except Exception as exc:
            stop_renewal_before_write()
            if reconstructing:
                error_code = "RECOVERY_METADATA_INVALID"
                safe_error = (
                    "RECOVERY_METADATA_INVALID: Stored email "
                    "metadata could not be reconstructed; email retained"
                )

            elif isinstance(exc, AIClassificationError):
                failure = AIClassificationError(exc.code)
                safe_error = str(failure)
                error_code = failure.code

            else:
                error_code = "PROCESSING_ERROR"
                safe_error = (
                    "PROCESSING_ERROR: Email processing failed; "
                    "email retained"
                )

            retry_after = None

            if error_code in {
                "AI_RATE_LIMIT",
                "AI_TIMEOUT",
                "AI_CONNECTION",
                "AI_OVERLOADED",
                "AI_SERVER_ERROR",
                "AI_CIRCUIT_OPEN",
                "AI_CIRCUIT_BUSY",
            }:
                breaker = getattr(classifier, "breaker", None)

                if breaker is not None:
                    status = breaker.snapshot()
                    retry_after = status.get("retry_in_seconds")

            with self.conn:
                # Only the current reservation owner may
                # record a processing failure.
                self.conn.execute("BEGIN IMMEDIATE")

                if not owns_reservation(
                    self.conn, email_id, token, now=utc_now()
                ):
                    raise ProcessingDeferredError(
                        "RESERVATION_LOST"
                    ) from None

                current = self.conn.execute(
                    "SELECT processed_at, error, attempt_count, "
                    "recovery_state, last_attempt_at FROM emails WHERE id=?",
                    (email_id,),
                ).fetchone()

                if current is not None and not (
                    current["processed_at"] and not current["error"]
                ):
                    # Do not replace a newer recorded decision or
                    # an existing terminal recovery state.
                    terminal = current["recovery_state"] in {
                        "BLOCKED", "REVIEW_REQUIRED",
                    }

                    newer = (
                        current["last_attempt_at"] is not None
                        and current["last_attempt_at"] > attempt_started
                    )

                    if not terminal and not newer:
                        decision = decide_failure(
                            error_code,
                            current["attempt_count"],
                            retry_after=retry_after,
                        )

                        self.conn.execute(
                            "UPDATE emails SET processed_at=NULL, error=?, "
                            "error_code=?, recovery_state=?, attempt_count=?, "
                            "last_attempt_at=?, next_retry_at=? WHERE id=? "
                            "AND (processed_at IS NULL OR error IS NOT NULL)",
                            (
                                safe_error,
                                decision.error_code,
                                decision.state,
                                decision.attempt_count,
                                attempt_started,
                                decision.next_retry_at,
                                email_id,
                            ),
                        )

                if not owns_reservation(
                    self.conn, email_id, token, now=utc_now()
                ):
                    raise ProcessingDeferredError(
                        "RESERVATION_LOST"
                    ) from None

                if not release_reservation_in_transaction(
                    self.conn, email_id, token
                ):
                    raise ProcessingDeferredError(
                        "RESERVATION_LOST"
                    ) from None

            log.warning(
                "Email processing blocked: %s", error_code
            )

            # Failed processing must never acknowledge the email.
            raise

        finally:
            # BaseException crash paths retain their existing no-write
            # semantics while still terminating the renewal worker.
            renewal.stop()
            renewal.join()

    # --------------------------------------------------------------

    def open_load_hours(self, staff_email: str) -> float:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(estimated_hours),0) FROM tasks WHERE staff_email=? AND status!='done'",
            (staff_email,)).fetchone()
        return float(row[0])

    def _create_task(self, draft, mail: ParsedEmail, email_id: int, *, administrator_review: bool = False) -> int:
        # Savepoints make this helper atomic even when its caller handles a
        # recoverable assignment failure and continues with review persistence.
        self.conn.execute("SAVEPOINT create_task")
        try:
            task_id = self._create_task_inner(draft, mail, email_id, administrator_review=administrator_review)
        except BaseException:
            self.conn.execute("ROLLBACK TO create_task")
            self.conn.execute("RELEASE create_task")
            raise
        self.conn.execute("RELEASE create_task")
        return task_id

    def _create_task_inner(self, draft, mail: ParsedEmail, email_id: int, *, administrator_review: bool = False) -> int:
        if not isinstance(draft.title, str) or not draft.title.strip() or draft.priority not in PRIORITIES:
            raise ValueError("Invalid task title or priority")
        if draft.due_date is not None and not isinstance(draft.due_date, date):
            raise ValueError("Invalid task deadline")
        estimate = self.default_hours if draft.estimated_hours is None else draft.estimated_hours
        if type(estimate) not in (int, float):
            raise ValueError("Invalid task estimate")
        try:
            estimate = float(estimate)
        except (OverflowError, ValueError):
            raise ValueError("Invalid task estimate") from None
        if not math.isfinite(estimate) or not 0.25 <= estimate <= 40:
            raise ValueError("Invalid task estimate")

        task_context = f"{draft.title}\n{draft.description or ''}"
        eligible_staff = []
        for person in self.dir.staff:
            if not eligible_for_automatic_assignment(person):
                continue
            active = self.conn.execute(
                "SELECT active FROM staff WHERE email=?", (person.email,)
            ).fetchone()
            if active is not None and active["active"] == 1:
                eligible_staff.append(person)
        suitable = self.dir.best_match(task_context, eligible_staff, mail.to + mail.delivered_to)
        if not administrator_review and (suitable is None or suitable.email != draft.assignee):
            raise AssignmentValidationError("Task assignee is inactive, undocumented, irrelevant, or ambiguous")

        due, reason = draft.due_date, draft.due_reason
        if due is None:
            due, reason = extract_deadline(f"{mail.subject}\n{mail.body}", mail.received_at, self.cal)
        hours = estimate
        today = mail.received_at.date()

        def plan(load: float):
            return allocate(received=mail.received_at, priority=draft.priority, estimated_hours=hours,
                            explicit_due=due, due_reason=reason, open_load_hours=load,
                            cal=self.cal, turnaround=self.turnaround)

        # Route against the normal turnaround so work goes to someone with room rather than
        # quietly pushing the deadline out; only push it when nobody can take it in time.
        alloc = plan(0)
        if administrator_review:
            # An administrator's confirmed choice is the allocation decision;
            # workload checks and override happen at the review endpoint.
            owner, suggested, note = draft.assignee, None, ""
        else:
            owner, suggested, note = self.route(draft.assignee, mail.sender, hours=hours, due=alloc.due_date,
                                                text=f"{draft.title}\n{draft.description}", today=today)
        self._require_active_staff(owner)

        worker = suggested or owner

        if not eligible_for_automatic_assignment(
            self.dir.by_email.get(worker)
        ):
            raise AssignmentValidationError("Final task worker is ineligible")

        self._require_active_staff(worker)
        if not availability(self.conn, worker, hours, alloc.due_date, self.cal, today).fits:
            alloc = plan(self.open_load_hours(worker))
        cur = self.conn.execute(
            """INSERT INTO tasks(staff_email, email_id, thread_id, title, description, requester, category,
               priority, status, estimated_hours, created_at, planned_start, due_date, due_source, due_reason,
               at_risk, updated_at, needs_delegation, suggested_email, allocation_note)
               VALUES (?,?,?,?,?,?,?,?,'open',?,?,?,?,?,?,?,?,?,?,?)""",
            (owner, email_id, mail.thread_id, draft.title, draft.description,
             f"{mail.sender_name} <{mail.sender}>" if mail.sender_name else mail.sender,
             draft.category, draft.priority, hours, mail.received_at.isoformat(sep=" ", timespec="seconds"),
             alloc.planned_start.isoformat(), alloc.due_date.isoformat(), alloc.due_source,
             alloc.due_reason, int(alloc.at_risk and not suggested), db.now(), int(bool(suggested)), suggested,
             note or None),
        )
        detail = f"from email '{mail.subject}' - due {alloc.due_date} ({alloc.due_source}: {alloc.due_reason})"
        if suggested:
            detail += f"; sent to manager to allocate (suggested: {suggested}; {note})"
        db.log_event(self.conn, cur.lastrowid, "created", detail)
        return cur.lastrowid

    def _complete_thread(self, mail: ParsedEmail) -> None:
        sender = self.dir.resolve(mail.sender)
        if not sender:
            return
        rows = self.conn.execute(
            "SELECT id FROM tasks WHERE thread_id=? AND status!='done' AND (staff_email=? OR suggested_email=? "
            "OR id IN (SELECT task_id FROM task_members WHERE staff_email=?)) LIMIT 2",
            (mail.thread_id, sender.email, sender.email, sender.email)).fetchall()
        # The classifier returns one thread-wide flag, not per-task completion
        # evidence. Do not close several independent tasks from that flag.
        if len(rows) != 1:
            return
        for r in rows:
            # The suggested person did the work before the manager delegated it: credit them.
            self.conn.execute("UPDATE tasks SET staff_email=?, needs_delegation=0 WHERE id=? AND needs_delegation=1 "
                              "AND suggested_email=?", (sender.email, r["id"], sender.email))
            self.conn.execute("UPDATE tasks SET status='done', needs_delegation=0, completed_at=?, updated_at=? "
                              "WHERE id=?",
                              (mail.received_at.isoformat(sep=" ", timespec="seconds"), db.now(), r["id"]))
            db.log_event(self.conn, r["id"], "completed", f"reply '{mail.subject}' reported it done",
                         actor=sender.email)


def refresh_risk(conn: sqlite3.Connection, cal: Calendar, today: date | None = None) -> None:
    """Recompute at_risk for open tasks from each person's current queue (earliest due first)."""
    today = today or date.today()
    start = cal.next_workday(today)
    rows = conn.execute(
        "SELECT id, staff_email, estimated_hours, due_date FROM tasks WHERE status!='done' "
        "ORDER BY staff_email, due_date, id").fetchall()
    cumulative: dict[str, float] = {}
    with conn:
        for r in rows:
            load = cumulative.get(r["staff_email"], 0.0) + float(r["estimated_hours"])
            cumulative[r["staff_email"]] = load
            due = date.fromisoformat(r["due_date"])
            available = cal.workdays_between(start, due) * cal.workday_hours
            conn.execute("UPDATE tasks SET at_risk=? WHERE id=?", (int(load > available), r["id"]))


def delegate(conn: sqlite3.Connection, task_id: int, to_email: str, actor: str, keep_as_member: bool) -> None:
    """Hand a task to someone else; optionally keep the previous owner on it as a team member."""
    t = conn.execute("SELECT staff_email FROM tasks WHERE id=?", (task_id,)).fetchone()
    if t is None or t["staff_email"] == to_email:
        return
    prev = t["staff_email"]
    conn.execute("UPDATE tasks SET staff_email=?, needs_delegation=0, delegated_by=?, delegated_at=?, updated_at=? "
                 "WHERE id=?", (to_email, actor, db.now(), db.now(), task_id))
    conn.execute("DELETE FROM task_members WHERE task_id=? AND staff_email=?", (task_id, to_email))
    if keep_as_member:
        add_member(conn, task_id, prev, actor, log=False)
    db.log_event(conn, task_id, "delegated",
                 f"{prev} -> {to_email}" + (f" ({prev} stays on the task team)" if keep_as_member else ""), actor)


def add_member(conn: sqlite3.Connection, task_id: int, email: str, actor: str, log: bool = True) -> None:
    owner = conn.execute("SELECT staff_email FROM tasks WHERE id=?", (task_id,)).fetchone()
    if owner is None or owner["staff_email"] == email:
        return
    cur = conn.execute("INSERT OR IGNORE INTO task_members(task_id, staff_email, added_by, added_at) "
                       "VALUES (?,?,?,?)", (task_id, email, actor, db.now()))
    if cur.rowcount and log:
        db.log_event(conn, task_id, "member added", email, actor)


def remove_member(conn: sqlite3.Connection, task_id: int, email: str, actor: str) -> None:
    cur = conn.execute("DELETE FROM task_members WHERE task_id=? AND staff_email=?", (task_id, email))
    if cur.rowcount:
        db.log_event(conn, task_id, "member removed", email, actor)
