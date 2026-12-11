"""Offline enforcement tests for additive Graph ingestion schema foundations."""
from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from mailtracker import db, restore
from mailtracker.schema_identity import inspect_schema_identity

ROOT = Path(__file__).resolve().parents[1]
LEGACY_DB_MODULE = ROOT / "audit-backups" / "610C-4D-4B-1" / "db.py.pre-schema-foundations.bak"
NOW = "2026-11-30T12:00:00Z"
EXPIRES = "2026-11-30T12:10:00Z"


def legacy_module():
    loader = importlib.machinery.SourceFileLoader("legacy_db_schema_for_test", str(LEGACY_DB_MODULE))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def staged_copy(source, destination):
    with closing(sqlite3.connect(str(source))) as source_connection, closing(
        sqlite3.connect(str(destination))
    ) as destination_connection:
        source_connection.backup(destination_connection)
        destination_connection.execute("PRAGMA journal_mode=DELETE")
    with closing(sqlite3.connect(str(destination))) as connection:
        return inspect_schema_identity(connection)


def seed_legacy_rows(conn):
    conn.execute("INSERT INTO staff(email,name,role) VALUES('seed-admin@example.test','Seed Admin','admin')")
    conn.execute("INSERT INTO users(email,password_hash) VALUES('seed-admin@example.test','synthetic-hash')")
    conn.execute("INSERT INTO emails(message_id) VALUES('seed-message@example.test')")
    email_id = conn.execute("SELECT id FROM emails WHERE message_id='seed-message@example.test'").fetchone()[0]
    task_id = conn.execute(
        "INSERT INTO tasks(staff_email,title,created_at,due_date) VALUES(?,?,?,?)",
        ('seed-admin@example.test', 'Seed task', NOW, '2026-12-01'),
    ).lastrowid
    conn.execute("INSERT INTO task_events(task_id,at,actor,action,detail) VALUES(?,?,?,?,?)",
                 (task_id, NOW, 'seed-admin@example.test', 'created', 'synthetic'))
    conn.execute(
        "INSERT INTO email_processing_reservations(email_id,reservation_token,reserved_at,expires_at) VALUES(?,?,?,?)",
        (email_id, 'seed-reservation-token', NOW, EXPIRES),
    )
    conn.execute("INSERT INTO mail_cursors(mailbox,folder,last_seen) VALUES(?,?,?)",
                 ('seed-admin@example.test', 'inbox', '2026-11-29T00:00:00Z'))
    conn.commit()


@pytest.fixture(params=('fresh', 'legacy-migrated'), ids=('fresh', 'legacy-migrated'))
def connection(request, tmp_path):
    path = tmp_path / f"{request.param}.sqlite3"
    if request.param == 'fresh':
        conn = db.connect(str(path))
        seed_legacy_rows(conn)
    else:
        source_path = path.with_name(path.stem + '-source.sqlite3')
        old = legacy_module().connect(str(source_path))
        seed_legacy_rows(old)
        old.close()
        source_hash = hashlib.sha256(source_path.read_bytes()).hexdigest()
        source_identity = staged_copy(source_path, path)
        restore._migrate_legacy_staging(path, source_identity)
        assert hashlib.sha256(source_path.read_bytes()).hexdigest() == source_hash
        conn = db.connect(str(path))
    try:
        yield conn
    finally:
        conn.close()


def create_email(conn, message_id='mail@example.test'):
    return conn.execute("INSERT INTO emails(message_id) VALUES(?)", (message_id,)).lastrowid


def create_quarantine(conn, item_id='graph-1', **kwargs):
    values = {
        'tenant': 'tenant-a', 'mailbox': 'worker@example.test', 'folder': 'inbox',
        'graph_item_id': item_id, 'error_code': 'MIME_PARSE_FAILED',
        'first_seen_at': NOW, 'last_seen_at': NOW,
    }
    values.update(kwargs)
    columns = ','.join(values)
    marks = ','.join('?' for _ in values)
    return conn.execute(
        f"INSERT INTO email_quarantine({columns}) VALUES({marks})", tuple(values.values())
    ).lastrowid


def create_source(conn, item_id='graph-1', *, status='IGNORED', email_id=None,
                  quarantine_id=None, removed_at=None, tenant='tenant-a', mailbox='worker@example.test',
                  folder='inbox', internet_message_id='<duplicate@example.test>'):
    return conn.execute(
        """INSERT INTO source_messages(
            tenant,mailbox,folder,graph_item_id,internet_message_id,email_id,quarantine_id,
            status,observed_at,updated_at,removed_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (tenant,mailbox,folder,item_id,internet_message_id,email_id,quarantine_id,
         status,NOW,NOW,removed_at),
    ).lastrowid


def create_event(conn, quarantine_id=None, **kwargs):
    values = {
        'quarantine_id': quarantine_id, 'actor_kind': 'SYSTEM', 'actor_email': None,
        'action': 'CREATED', 'occurred_at': NOW, 'reason_code': 'MIME_PARSE_FAILED',
    }
    values.update(kwargs)
    columns = ','.join(values)
    marks = ','.join('?' for _ in values)
    return conn.execute(
        f"INSERT INTO quarantine_events({columns}) VALUES({marks})", tuple(values.values())
    ).lastrowid


def test_fresh_schema_objects_columns_defaults_indexes_triggers_and_foreign_keys(connection):
    conn = connection
    objects = {r['name'] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert {'mail_cursors','source_messages','email_quarantine','quarantine_events'} <= objects
    cursor_columns = {r['name']: r for r in conn.execute('PRAGMA table_info(mail_cursors)')}
    assert {'last_seen','state_version','state_kind','cursor_url','revision'} <= cursor_columns.keys()
    assert cursor_columns['revision']['dflt_value'] == '0'
    assert {r['name'] for r in conn.execute('PRAGMA table_info(source_messages)')} >= {
        'tenant','mailbox','folder','graph_item_id','internet_message_id','email_id',
        'quarantine_id','status','observed_at','updated_at','removed_at'}
    assert {r['name'] for r in conn.execute('PRAGMA table_info(email_quarantine)')} >= {
        'raw_mime','raw_sha256','raw_size','reviewer_email','reviewed_at','resolution_code'}
    indexes = {r['name'] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {'idx_email_quarantine_status_first_seen','idx_source_messages_email',
            'idx_source_messages_quarantine','idx_source_messages_status_observed',
            'idx_quarantine_events_quarantine_time'} <= indexes
    triggers = {r['name'] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {'trg_mail_cursors_state_insert','trg_mail_cursors_state_update',
            'trg_source_messages_quarantine_identity_insert',
            'trg_source_messages_quarantine_identity_update'} <= triggers
    assert {r['table'] for r in conn.execute('PRAGMA foreign_key_list(source_messages)')} >= {
        'emails','email_quarantine'}
    assert {r['table'] for r in conn.execute('PRAGMA foreign_key_list(quarantine_events)')} >= {
        'email_quarantine','staff'}
    cursor = conn.execute("SELECT state_version,state_kind,cursor_url,revision FROM mail_cursors WHERE mailbox='seed-admin@example.test'").fetchone()
    assert tuple(cursor) == (None,None,None,0)


def test_legacy_migration_preserves_existing_application_rows(connection):
    conn = connection
    expected = {'staff': 1, 'users': 1, 'emails': 1, 'tasks': 1, 'task_events': 1,
                'email_processing_reservations': 1, 'mail_cursors': 1}
    for table, count in expected.items():
        assert conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] == count
    row = conn.execute("SELECT last_seen FROM mail_cursors WHERE mailbox='seed-admin@example.test'").fetchone()
    assert row[0] == '2026-11-29T00:00:00Z'


def schema_signature(conn):
    names = ('mail_cursors','source_messages','email_quarantine','quarantine_events')
    return {
        name: tuple((r['name'],r['type'],r['notnull'],r['dflt_value'],r['pk'])
                    for r in conn.execute(f'PRAGMA table_info({name})'))
        for name in names
    }


def test_repeated_initialization_and_fresh_migrated_schema_equivalence(connection, tmp_path):
    before = schema_signature(connection)
    # Reinitialize the same file, preserving object definitions and existing records.
    database_path = Path(connection.execute('PRAGMA database_list').fetchone()['file'])
    connection.close()
    again = db.connect(str(database_path))
    try:
        assert schema_signature(again) == before
        assert again.execute("SELECT COUNT(*) FROM staff WHERE email='seed-admin@example.test'").fetchone()[0] == 1
    finally:
        again.close()


def test_fresh_and_migrated_schema_column_signatures_match(tmp_path):
    fresh = db.connect(str(tmp_path / 'fresh-signature.db'))
    source_path = tmp_path / 'legacy-signature-source.db'
    old = legacy_module().connect(str(source_path))
    old.close()
    migrated_path = tmp_path / 'legacy-signature.db'
    source_identity = staged_copy(source_path, migrated_path)
    restore._migrate_legacy_staging(migrated_path, source_identity)
    migrated = db.connect(str(migrated_path))
    try:
        assert schema_signature(fresh) == schema_signature(migrated)
    finally:
        fresh.close()
        migrated.close()


def test_partial_unmarked_migration_is_rejected_without_repair(tmp_path):
    path = tmp_path / 'interrupted.db'
    old = legacy_module().connect(str(path))
    seed_legacy_rows(old)
    old.close()
    interrupted = sqlite3.connect(path)
    interrupted.execute('ALTER TABLE mail_cursors ADD COLUMN state_version INTEGER')
    interrupted.execute('ALTER TABLE mail_cursors ADD COLUMN state_kind TEXT')
    interrupted.commit()
    interrupted.close()
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(db.SchemaIdentityError):
        db.connect(str(path))
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    check = sqlite3.connect(path)
    try:
        assert check.execute('PRAGMA application_id').fetchone()[0] == 0
        assert check.execute('PRAGMA user_version').fetchone()[0] == 0
        assert {'state_version','state_kind'} <= {
            row[1] for row in check.execute('PRAGMA table_info(mail_cursors)')}
        assert check.execute("SELECT last_seen FROM mail_cursors WHERE mailbox='seed-admin@example.test'").fetchone()[0] == '2026-11-29T00:00:00Z'
        assert check.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert check.execute('PRAGMA foreign_key_check').fetchall() == []
    finally:
        check.close()

@pytest.mark.parametrize('version,kind,url,revision,valid', [
    (None,None,None,0,True), (1,'INITIAL',None,0,True), (1,'NEXT','https://graph.microsoft.com/page',3,True),
    (1,'DELTA','opaque-url',4,True), (1,'RESYNC',None,5,True),
    (0,'INITIAL',None,0,False), (1,'UNKNOWN',None,0,False), (1,'DELTA',None,-1,False),
])
def test_cursor_state_constraints_insert_and_null_compatibility(connection, version, kind, url, revision, valid):
    conn = connection
    if valid:
        conn.execute("INSERT INTO mail_cursors(mailbox,folder,last_seen,state_version,state_kind,cursor_url,revision) VALUES(?,?,?,?,?,?,?)",
                     (f'{version}-{kind}-{revision}@example.test','inbox',NOW,version,kind,url,revision))
    else:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO mail_cursors(mailbox,folder,last_seen,state_version,state_kind,cursor_url,revision) VALUES(?,?,?,?,?,?,?)",
                         (f'{version}-{kind}-{revision}@example.test','inbox',NOW,version,kind,url,revision))


def test_cursor_state_constraints_apply_on_update(connection):
    conn = connection
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE mail_cursors SET state_kind='BROKEN' WHERE mailbox='seed-admin@example.test'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE mail_cursors SET revision=-1 WHERE mailbox='seed-admin@example.test'")


def test_graph_source_identity_is_unique_composite(connection):
    conn = connection
    create_source(conn, 'same-id')
    with pytest.raises(sqlite3.IntegrityError):
        create_source(conn, 'same-id')
    create_source(conn, 'same-id', mailbox='other@example.test')
    create_source(conn, 'same-id', folder='sentitems')
    create_source(conn, 'same-id', tenant='tenant-b')


def test_internet_message_id_may_repeat_across_graph_sources(connection):
    conn = connection
    eid = create_email(conn, 'one-message@example.test')
    create_source(conn, 'g1', status='STORED', email_id=eid)
    create_source(conn, 'g2', status='STORED', email_id=eid, mailbox='other@example.test')
    assert conn.execute("SELECT COUNT(*) FROM source_messages WHERE internet_message_id='<duplicate@example.test>'").fetchone()[0] == 2


@pytest.mark.parametrize('status,email_ref,quarantine_ref,removed,valid', [
    ('STORED','email',None,None,True), ('QUARANTINED',None,'quarantine',None,True),
    ('IGNORED',None,None,None,True), ('TOMBSTONED',None,None,NOW,True),
    ('STORED',None,None,None,False), ('QUARANTINED',None,None,None,False),
    ('IGNORED','email',None,None,False), ('TOMBSTONED',None,None,None,False),
    ('BAD',None,None,None,False),
])
def test_source_disposition_and_reference_consistency(connection, status, email_ref, quarantine_ref, removed, valid):
    conn = connection
    eid = create_email(conn) if email_ref else None
    qid = create_quarantine(conn) if quarantine_ref else None
    if valid:
        create_source(conn, status=status, email_id=eid, quarantine_id=qid, removed_at=removed)
    else:
        with pytest.raises(sqlite3.IntegrityError):
            create_source(conn, status=status, email_id=eid, quarantine_id=qid, removed_at=removed)


def test_source_missing_references_are_rejected(connection):
    with pytest.raises(sqlite3.IntegrityError):
        create_source(connection, status='STORED', email_id=999999)
    with pytest.raises(sqlite3.IntegrityError):
        create_source(connection, status='QUARANTINED', quarantine_id=999999)


def test_source_quarantine_identity_mismatch_rejected_on_insert_and_update(connection):
    conn = connection
    qid = create_quarantine(conn, 'q-item')
    with pytest.raises(sqlite3.IntegrityError):
        create_source(conn, 'different-item', status='QUARANTINED', quarantine_id=qid)
    sid = create_source(conn, 'valid-item')
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE source_messages SET status='QUARANTINED',quarantine_id=? WHERE id=?", (qid,sid))
    assert tuple(conn.execute('SELECT status,quarantine_id FROM source_messages WHERE id=?',(sid,)).fetchone()) == ('IGNORED',None)


@pytest.mark.parametrize('field,value', [('status','BAD'),('error_code','RAW_MIME_IN_LOGS')])
def test_quarantine_status_and_error_code_constraints(connection, field, value):
    conn = connection
    with pytest.raises(sqlite3.IntegrityError):
        create_quarantine(conn, field, **{field:value})


def test_raw_mime_hash_size_consistency_and_exact_limit(connection):
    conn = connection
    payload = b'x' * (5 * 1024 * 1024)
    digest = hashlib.sha256(payload).hexdigest()
    create_quarantine(conn, 'exact-limit', raw_mime=sqlite3.Binary(payload), raw_sha256=digest, raw_size=len(payload))
    cases = [
        ('missing-hash', sqlite3.Binary(b'x'), None, 1),
        ('wrong-size', sqlite3.Binary(b'xy'), hashlib.sha256(b'xy').hexdigest(), 1),
        ('wrong-hash-length', sqlite3.Binary(b'x'), 'bad', 1),
        ('missing-size', sqlite3.Binary(b'x'), hashlib.sha256(b'x').hexdigest(), None),
        ('metadata-without-raw', None, hashlib.sha256(b'x').hexdigest(), 1),
    ]
    for item, raw, sha, size in cases:
        with pytest.raises(sqlite3.IntegrityError):
            create_quarantine(conn, item, raw_mime=raw, raw_sha256=sha, raw_size=size)
    oversized = b'y' * (5 * 1024 * 1024 + 1)
    with pytest.raises(sqlite3.IntegrityError):
        create_quarantine(conn, 'too-large', raw_mime=sqlite3.Binary(oversized),
                          raw_sha256=hashlib.sha256(oversized).hexdigest(), raw_size=len(oversized))


@pytest.mark.parametrize('reviewer,reviewed,valid', [
    (None,None,True), ('seed-admin@example.test',NOW,True),
    ('seed-admin@example.test',None,False), (None,NOW,False), ('missing@example.test',NOW,False),
])
def test_quarantine_reviewer_metadata_consistency(connection, reviewer, reviewed, valid):
    conn = connection
    values = {'reviewer_email':reviewer,'reviewed_at':reviewed}
    if valid:
        create_quarantine(conn, 'review-'+str(reviewer)+str(reviewed), **values)
    else:
        with pytest.raises(sqlite3.IntegrityError):
            create_quarantine(conn, 'review-'+str(reviewer)+str(reviewed), **values)


def test_quarantine_events_constraints_and_orphan_rejection(connection):
    conn = connection
    qid = create_quarantine(conn)
    create_event(conn, qid)
    create_event(conn, qid, actor_kind='ADMIN', actor_email='seed-admin@example.test',
                 action='REVIEWED', reason_code='REVIEW_NOTE')
    invalid = [
        {'quarantine_id':999999}, {'actor_kind':'ADMIN','actor_email':None},
        {'actor_kind':'SYSTEM','actor_email':'seed-admin@example.test'}, {'action':'UNKNOWN'},
        {'reason_code':'PRIVATE_EMAIL_BODY'}, {'actor_kind':'ADMIN','actor_email':'missing@example.test'},
    ]
    for values in invalid:
        with pytest.raises(sqlite3.IntegrityError):
            create_event(conn, **({'quarantine_id': qid, **values}))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO quarantine_events(quarantine_id,actor_kind,action,occurred_at,reason_code) VALUES(999999,'SYSTEM','CREATED',?,'MIME_PARSE_FAILED')",(NOW,))


def test_foreign_key_deletion_behavior_preserves_referenced_audit_evidence(connection):
    conn = connection
    eid = create_email(conn, 'referenced@example.test')
    create_source(conn, 'stored-ref', status='STORED', email_id=eid)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute('DELETE FROM emails WHERE id=?',(eid,))
    qid = create_quarantine(conn, 'audited-ref')
    create_source(conn, 'audited-ref', status='QUARANTINED', quarantine_id=qid)
    event_id = create_event(conn, qid)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute('DELETE FROM email_quarantine WHERE id=?',(qid,))
    assert conn.execute('SELECT COUNT(*) FROM quarantine_events WHERE id=?',(event_id,)).fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM staff WHERE email='seed-admin@example.test'")


def test_integrity_and_foreign_key_checks(connection):
    assert connection.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert connection.execute('PRAGMA foreign_key_check').fetchall() == []
