"""Offline transaction ownership tests for durable email storage."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest

from mailtracker import db
from mailtracker.classifier import Classification, Directory, RuleClassifier, TaskDraft
from mailtracker.config import load_config, load_staff
from mailtracker.email_recovery import EmailRecoveryError, reconstruct_email
from mailtracker.mailparse import ParsedEmail
from mailtracker.pipeline import Pipeline, ProcessingDeferredError

ROOT = Path(__file__).resolve().parents[1]
STAMP = datetime(2026, 11, 30, 12, 0, 0)


def make_mail(message_id: str, *, subject='Synthetic task', body='Synthetic body', to=None,
              automated=False) -> ParsedEmail:
    return ParsedEmail(
        message_id=message_id,
        thread_id=message_id,
        sender='client@example.test',
        sender_name='Synthetic Client',
        to=list(to or []),
        cc=['copy@example.test'],
        delivered_to=['sipho@avemel.com'],
        subject=subject,
        received_at=STAMP,
        body=body,
        is_automated=automated,
        attachments=['synthetic.txt'],
    )


def make_raw(message_id: str) -> bytes:
    message = EmailMessage()
    message['From'] = 'client@example.test'
    message['To'] = 'sipho@avemel.com'
    message['Subject'] = 'VAT return'
    message['Date'] = 'Mon, 30 Nov 2026 12:00:00 +0200'
    message['Message-ID'] = message_id
    message.set_content('Please submit the VAT return by 10 December.')
    return bytes(message)


class CountingRuleClassifier(RuleClassifier):
    def __init__(self, directory):
        super().__init__(directory)
        self.calls = 0

    def classify(self, mail, today=None):
        self.calls += 1
        return super().classify(mail, today)


@pytest.fixture
def storage(tmp_path):
    database_path = tmp_path / 'transactional-storage.sqlite3'
    conn = db.connect(str(database_path))
    observer = db.connect(str(database_path))
    staff = load_staff(ROOT / 'staff.example.yaml')
    db.sync_staff(conn, staff)
    directory = Directory(staff)
    classifier = CountingRuleClassifier(directory)
    config = load_config(ROOT / 'config.example.yaml')
    config['database'] = str(database_path)
    config['routing']['mode'] = 'direct'
    pipeline = Pipeline(conn, config, directory, classifier)
    try:
        yield SimpleNamespace(
            conn=conn, observer=observer, pipeline=pipeline,
            classifier=classifier, path=database_path,
        )
    finally:
        observer.close()
        conn.close()


def count(conn, table):
    return conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]


def test_public_wrapper_commits_and_is_durable(storage):
    email_id = storage.pipeline.store_email(make_mail('<wrapper@example.test>'))
    row = storage.observer.execute('SELECT * FROM emails WHERE id=?', (email_id,)).fetchone()
    assert row is not None
    assert row['message_id'] == '<wrapper@example.test>'
    assert row['recovery_version'] == 1
    assert not storage.conn.in_transaction


def test_helper_requires_active_transaction(storage):
    with pytest.raises(RuntimeError, match='active caller transaction'):
        storage.pipeline.store_email_in_transaction(make_mail('<no-transaction@example.test>'))
    assert not storage.conn.in_transaction
    assert storage.observer.execute(
        "SELECT 1 FROM emails WHERE message_id='<no-transaction@example.test>'"
    ).fetchone() is None


def test_wrapper_rejects_caller_transaction_without_commit_or_rollback(storage):
    storage.conn.execute('BEGIN')
    storage.conn.execute("INSERT INTO emails(message_id) VALUES('<caller-marker@example.test>')")
    with pytest.raises(RuntimeError, match='use store_email_in_transaction'):
        storage.pipeline.store_email(make_mail('<wrapper-rejected@example.test>'))
    assert storage.conn.in_transaction
    assert storage.conn.execute(
        "SELECT 1 FROM emails WHERE message_id='<caller-marker@example.test>'"
    ).fetchone() is not None
    assert storage.observer.execute(
        "SELECT 1 FROM emails WHERE message_id='<caller-marker@example.test>'"
    ).fetchone() is None
    storage.conn.rollback()
    assert storage.observer.execute(
        "SELECT 1 FROM emails WHERE message_id='<caller-marker@example.test>'"
    ).fetchone() is None


def test_single_and_multiple_helper_writes_are_invisible_until_commit(storage):
    conn = storage.conn
    conn.execute('BEGIN')
    first = storage.pipeline.store_email_in_transaction(make_mail('<single@example.test>'))
    assert conn.in_transaction
    assert storage.observer.execute('SELECT 1 FROM emails WHERE id=?', (first,)).fetchone() is None
    conn.commit()
    assert storage.observer.execute('SELECT 1 FROM emails WHERE id=?', (first,)).fetchone() is not None

    conn.execute('BEGIN')
    ids = [
        storage.pipeline.store_email_in_transaction(make_mail('<multi-a@example.test>')),
        storage.pipeline.store_email_in_transaction(make_mail('<multi-b@example.test>')),
    ]
    assert storage.observer.execute(
        'SELECT COUNT(*) FROM emails WHERE id IN (?,?)', ids
    ).fetchone()[0] == 0
    conn.commit()
    assert storage.observer.execute(
        'SELECT COUNT(*) FROM emails WHERE id IN (?,?)', ids
    ).fetchone()[0] == 2


def test_single_and_multiple_helper_writes_rollback(storage):
    conn = storage.conn
    conn.execute('BEGIN')
    single = storage.pipeline.store_email_in_transaction(make_mail('<single-rollback@example.test>'))
    conn.rollback()
    assert storage.observer.execute('SELECT 1 FROM emails WHERE id=?', (single,)).fetchone() is None

    conn.execute('BEGIN')
    ids = [
        storage.pipeline.store_email_in_transaction(make_mail('<multi-rollback-a@example.test>')),
        storage.pipeline.store_email_in_transaction(make_mail('<multi-rollback-b@example.test>')),
    ]
    conn.rollback()
    assert storage.observer.execute(
        'SELECT COUNT(*) FROM emails WHERE id IN (?,?)', ids
    ).fetchone()[0] == 0


def test_failure_during_subsequent_write_leaves_rollback_to_caller(storage):
    conn = storage.conn
    conn.execute("""CREATE TRIGGER fail_synthetic_email
        BEFORE INSERT ON emails WHEN NEW.message_id='<force-failure@example.test>'
        BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END""")
    conn.commit()
    conn.execute('BEGIN')
    first = storage.pipeline.store_email_in_transaction(make_mail('<before-failure@example.test>'))
    with pytest.raises(sqlite3.IntegrityError, match='synthetic write failure'):
        storage.pipeline.store_email_in_transaction(make_mail('<force-failure@example.test>'))
    assert conn.in_transaction
    assert storage.observer.execute('SELECT 1 FROM emails WHERE id=?', (first,)).fetchone() is None
    conn.rollback()
    assert storage.observer.execute('SELECT 1 FROM emails WHERE id=?', (first,)).fetchone() is None


def test_invalid_recovery_metadata_does_not_commit_or_rollback_caller_work(storage):
    invalid = make_mail('<invalid-metadata@example.test>')
    invalid.to = ('not', 'a', 'list')
    before = count(storage.observer, 'emails')
    with pytest.raises(EmailRecoveryError):
        storage.pipeline.store_email(invalid)
    assert not storage.conn.in_transaction
    assert count(storage.observer, 'emails') == before

    storage.conn.execute('BEGIN')
    storage.conn.execute("INSERT INTO emails(message_id) VALUES('<caller-work@example.test>')")
    with pytest.raises(EmailRecoveryError):
        storage.pipeline.store_email_in_transaction(invalid)
    assert storage.conn.in_transaction
    assert storage.observer.execute(
        "SELECT 1 FROM emails WHERE message_id='<caller-work@example.test>'"
    ).fetchone() is None
    storage.conn.rollback()
    assert storage.observer.execute(
        "SELECT 1 FROM emails WHERE message_id='<caller-work@example.test>'"
    ).fetchone() is None


def test_completed_duplicate_is_unchanged(storage):
    original_id = storage.pipeline.store_email(make_mail('<completed@example.test>'))
    storage.conn.execute(
        "UPDATE emails SET processed_at='completed-at',engine='original-engine',"
        "actionable=1,summary='original summary',error=NULL WHERE id=?",
        (original_id,),
    )
    storage.conn.commit()
    before = tuple(storage.observer.execute('SELECT * FROM emails WHERE id=?', (original_id,)).fetchone())
    returned_id = storage.pipeline.store_email(
        make_mail('<completed@example.test>', subject='replacement', body='replacement body')
    )
    after = tuple(storage.observer.execute('SELECT * FROM emails WHERE id=?', (original_id,)).fetchone())
    assert returned_id == original_id
    assert after == before


def test_pending_duplicate_preserves_existing_metadata(storage):
    email_id = storage.pipeline.store_email(make_mail('<pending@example.test>', subject='original', body='original body'))
    storage.pipeline.store_email(make_mail('<pending@example.test>', subject='new', body='new body'))
    row = storage.observer.execute('SELECT * FROM emails WHERE id=?', (email_id,)).fetchone()
    assert row['subject'] == 'original'
    assert row['body'] == 'original body'
    assert row['recovery_state'] == 'PENDING'


def test_legacy_metadata_upgrade_commit_and_rollback(storage):
    conn = storage.conn
    conn.execute("INSERT INTO emails(message_id,subject,body,recovery_version,recovery_state) VALUES(?,?,?,?,?)",
                 ('<legacy-commit@example.test>','old subject','old body',0,None))
    conn.execute("INSERT INTO emails(message_id,subject,body,recovery_version,recovery_state) VALUES(?,?,?,?,?)",
                 ('<legacy-rollback@example.test>','old subject','old body',0,None))
    conn.commit()

    conn.execute('BEGIN')
    commit_id = storage.pipeline.store_email_in_transaction(
        make_mail('<legacy-commit@example.test>', subject='upgraded subject', body='upgraded body')
    )
    conn.commit()
    committed = storage.observer.execute('SELECT * FROM emails WHERE id=?',(commit_id,)).fetchone()
    assert committed['recovery_version'] == 1
    assert committed['subject'] == 'upgraded subject'
    assert committed['body'] == 'upgraded body'

    conn.execute('BEGIN')
    rollback_id = storage.pipeline.store_email_in_transaction(
        make_mail('<legacy-rollback@example.test>', subject='not committed', body='not committed')
    )
    assert conn.execute('SELECT recovery_version FROM emails WHERE id=?',(rollback_id,)).fetchone()[0] == 1
    conn.rollback()
    rolled_back = storage.observer.execute('SELECT * FROM emails WHERE id=?',(rollback_id,)).fetchone()
    assert rolled_back['recovery_version'] == 0
    assert rolled_back['subject'] == 'old subject'
    assert rolled_back['body'] == 'old body'


def test_stored_recovery_metadata_reconstructs_email(storage):
    email_id = storage.pipeline.store_email(make_mail('<reconstruct@example.test>', to=['sipho@avemel.com']))
    row = storage.observer.execute('SELECT * FROM emails WHERE id=?',(email_id,)).fetchone()
    recovered = reconstruct_email(row)
    assert recovered.message_id == '<reconstruct@example.test>'
    assert recovered.thread_id == '<reconstruct@example.test>'
    assert recovered.to == ['sipho@avemel.com']
    assert recovered.cc == ['copy@example.test']
    assert recovered.delivered_to == ['sipho@avemel.com']
    assert recovered.attachments == ['synthetic.txt']
    assert recovered.body == 'Synthetic body'


def test_storage_alone_does_not_classify_or_create_processing_rows(storage):
    raw_id = storage.pipeline.store_raw(make_raw('<raw-only@example.test>'))
    storage.conn.execute('BEGIN')
    helper_id = storage.pipeline.store_email_in_transaction(make_mail('<helper-only@example.test>'))
    storage.conn.commit()
    assert raw_id != helper_id
    assert storage.classifier.calls == 0
    for table in ('tasks','task_events','email_processing_reservations'):
        assert count(storage.observer, table) == 0
    assert count(storage.observer, 'emails') == 2


def test_ingest_and_ingest_raw_keep_classification_compatibility(storage):
    parsed_ids = storage.pipeline.ingest(
        make_mail('<ingest-compat@example.test>', subject='VAT', body='Please submit the VAT return by 10 December.', to=['sipho@avemel.com'])
    )
    raw = make_raw('<ingest-raw-compat@example.test>')
    raw_ids = storage.pipeline.ingest_raw(raw)
    assert len(parsed_ids) == 1
    assert len(raw_ids) == 1
    assert storage.classifier.calls == 2
    assert storage.observer.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 2
    assert storage.observer.execute('SELECT COUNT(*) FROM task_events').fetchone()[0] == 2
    assert storage.pipeline.ingest_raw(raw) == []
    assert storage.observer.execute('SELECT COUNT(*) FROM tasks').fetchone()[0] == 2


def test_integrity_and_foreign_key_checks(storage):
    storage.pipeline.store_email(make_mail('<integrity@example.test>'))
    assert storage.conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert storage.conn.execute('PRAGMA foreign_key_check').fetchall() == []


class MixedReviewClassifier:
    def __init__(self):
        self.calls = 0

    def classify(self, mail):
        self.calls += 1
        return Classification(True, "Two actionable requests", [TaskDraft(
            "Reconcile VAT return", "sipho@avemel.com", "Prepare VAT tax records", "high")],
            unresolved=[TaskDraft("Confirm supplier terms", None, "Confirm renewal terms", "normal",
                                  unresolved_reason="No unique responsibility match.")])


def test_mixed_result_persists_valid_task_and_stable_review_only_once(storage):
    classifier = MixedReviewClassifier()
    storage.pipeline.classifier = classifier
    mail = make_mail('<mixed-review@example.test>', subject="VAT and supplier work",
                     body="Please reconcile VAT and confirm supplier terms.", to=["sipho@avemel.com"])
    task_ids = storage.pipeline.ingest(mail)
    assert len(task_ids) == 1
    email = storage.conn.execute("SELECT * FROM emails WHERE message_id=?", (mail.message_id,)).fetchone()
    assert email["actionable"] == 1 and email["recovery_state"] == "REVIEW_REQUIRED" and email["processed_at"] is None
    review = storage.conn.execute("SELECT * FROM admin_task_reviews WHERE email_id=?", (email["id"],)).fetchone()
    assert review["title"] == "Confirm supplier terms" and review["priority"] == "normal"
    assert review["unresolved_reason"] == "No unique responsibility match."
    assert len(review["item_key"]) == 64
    before = storage.conn.execute("SELECT count(*) FROM tasks WHERE email_id=?", (email["id"],)).fetchone()[0]
    with pytest.raises(ProcessingDeferredError, match="MANUAL_REVIEW_REQUIRED"):
        storage.pipeline.ingest(mail)
    assert storage.pipeline.process_due_stored_emails() == 0
    assert classifier.calls == 1
    assert storage.conn.execute("SELECT count(*) FROM tasks WHERE email_id=?", (email["id"],)).fetchone()[0] == before
    assert count(storage.conn, "admin_task_reviews") == 1


def test_identical_unresolved_occurrences_get_distinct_stable_identities(storage):
    class RepeatedUnresolved:
        def classify(self, mail):
            item = TaskDraft("Confirm supplier terms", None, "Confirm renewal terms", "normal",
                             unresolved_reason="No unique responsibility match.")
            return Classification(True, "Two independent requests", [], unresolved=[item, item])
    storage.pipeline.classifier = RepeatedUnresolved()
    mail = make_mail('<repeated-review@example.test>')
    assert storage.pipeline.ingest(mail) == []
    rows = storage.conn.execute("SELECT item_key,title FROM admin_task_reviews ORDER BY id").fetchall()
    assert len(rows) == 2 and rows[0][0] != rows[1][0]
    keys = [row[0] for row in rows]
    with pytest.raises(ProcessingDeferredError, match="MANUAL_REVIEW_REQUIRED"):
        storage.pipeline.ingest(mail)
    assert [row[0] for row in storage.conn.execute(
        "SELECT item_key FROM admin_task_reviews ORDER BY id").fetchall()] == keys


def test_review_insert_failure_rolls_back_assigned_task(storage):
    storage.pipeline.classifier = MixedReviewClassifier()
    with storage.conn:
        storage.conn.execute("""CREATE TRIGGER fail_review_insert BEFORE INSERT ON admin_task_reviews
            BEGIN SELECT RAISE(ABORT,'injected review failure'); END""")
    before = count(storage.conn, "tasks")
    with pytest.raises(Exception):
        storage.pipeline.ingest(make_mail('<review-rollback@example.test>', subject="VAT work",
                                           body="Please reconcile VAT.", to=["sipho@avemel.com"]))
    assert count(storage.conn, "tasks") == before
    assert count(storage.conn, "admin_task_reviews") == 0
    assert storage.conn.execute("SELECT recovery_state FROM emails WHERE message_id=?",
                                ('<review-rollback@example.test>',)).fetchone()[0] == "RETRY_WAIT"
    assert count(storage.conn, "task_events") == 0
    assert count(storage.conn, "email_processing_reservations") == 0
    assert storage.observer.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert storage.observer.execute('PRAGMA foreign_key_check').fetchall() == []


def test_invalid_task_data_rolls_back_without_review_conversion(storage):
    class InvalidTaskClassifier:
        def classify(self, mail):
            return Classification(True, "Invalid estimate", [TaskDraft(
                "Keep this invalid task", "sipho@avemel.com", "Invalid estimate", "normal",
                estimated_hours=float("nan"))])
    storage.pipeline.classifier = InvalidTaskClassifier()
    with pytest.raises(Exception):
        storage.pipeline.ingest(make_mail('<invalid-task@example.test>', to=["sipho@avemel.com"]))
    row = storage.conn.execute("SELECT recovery_state FROM emails WHERE message_id=?",
                               ('<invalid-task@example.test>',)).fetchone()
    assert row[0] == "RETRY_WAIT"
    assert count(storage.conn, "tasks") == 0
    assert count(storage.conn, "task_events") == 0
    assert count(storage.conn, "admin_task_reviews") == 0
    assert count(storage.conn, "email_processing_reservations") == 0
