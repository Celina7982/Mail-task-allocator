"""Offline contract tests for the standalone Graph delta cursor helpers."""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import FrozenInstanceError

import pytest

from mailtracker.db import connect
from mailtracker.graph_delta_cursor import (
    CURSOR_VERSION,
    CursorConflictError,
    CursorKind,
    CursorStateError,
    CursorTransactionRequiredError,
    CursorUrlError,
    UnsupportedCursorVersionError,
    compare_and_swap_cursor_in_transaction,
    initialize_cursor_in_transaction,
    load_cursor_state,
    validate_cursor_url,
)


MAILBOX = "admin2@avemel.com"
FOLDER = "inbox"
BASE = f"https://graph.microsoft.com/v1.0/users/{MAILBOX}/mailFolders/{FOLDER}/messages/delta"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "cursor.sqlite3"
    conn = connect(path)
    conn.row_factory = sqlite3.Row
    conn.commit()
    try:
        yield conn, path
    finally:
        conn.close()


def begin(conn):
    if not conn.in_transaction:
        conn.execute("BEGIN")


def initialize(conn, url=BASE, mailbox=MAILBOX, folder=FOLDER):
    begin(conn)
    state = initialize_cursor_in_transaction(
        conn, mailbox, folder, cursor_url=url, last_seen="2026-01-01T00:00:00Z"
    )
    return state


def advance(conn, state, kind, url=None):
    begin(conn)
    return compare_and_swap_cursor_in_transaction(
        conn, state.mailbox, state.folder,
        expected_revision=state.revision, new_state=kind,
        cursor_url=url or state.cursor_url,
    )


def test_explicit_initialization_legacy_preservation_and_immutable_state(db):
    conn, _ = db
    conn.execute("INSERT INTO mail_cursors(mailbox,folder,last_seen) VALUES (?,?,?)",
                 (MAILBOX, FOLDER, "legacy-value"))
    legacy = load_cursor_state(conn, MAILBOX, FOLDER)
    assert legacy.is_legacy and legacy.last_seen == "legacy-value"
    assert legacy.state_version is None and legacy.cursor_url is None
    with pytest.raises(CursorConflictError):
        initialize(conn, mailbox=MAILBOX, folder=FOLDER)
    assert load_cursor_state(conn, MAILBOX, FOLDER) == legacy

    other_url = "https://graph.microsoft.com/v1.0/users/second@avemel.com/mailFolders/sentitems/messages/delta"
    state = initialize(conn, url=other_url, mailbox="second@avemel.com", folder="sentitems")
    assert state.state_version == CURSOR_VERSION
    assert state.state_kind is CursorKind.INITIAL
    assert state.revision == 0
    with pytest.raises(FrozenInstanceError):
        state.revision = 99
    conn.rollback()
    assert load_cursor_state(conn, "second@avemel.com", "sentitems") is None


@pytest.mark.parametrize("start,target", [
    (CursorKind.INITIAL, CursorKind.NEXT),
    (CursorKind.INITIAL, CursorKind.DELTA),
    (CursorKind.INITIAL, CursorKind.RESYNC),
    (CursorKind.NEXT, CursorKind.NEXT),
    (CursorKind.NEXT, CursorKind.DELTA),
    (CursorKind.NEXT, CursorKind.RESYNC),
    (CursorKind.DELTA, CursorKind.NEXT),
    (CursorKind.DELTA, CursorKind.DELTA),
    (CursorKind.DELTA, CursorKind.RESYNC),
    (CursorKind.RESYNC, CursorKind.NEXT),
    (CursorKind.RESYNC, CursorKind.DELTA),
    (CursorKind.RESYNC, CursorKind.RESYNC),
])
def test_allowed_transitions_increment_revision_once(db, start, target):
    conn, _ = db
    state = initialize(conn)
    if start is not CursorKind.INITIAL:
        state = advance(conn, state, start)
        conn.commit()
    updated = advance(conn, state, target)
    assert updated.state_kind is target
    assert updated.revision == state.revision + 1
    assert conn.execute("SELECT revision FROM mail_cursors WHERE mailbox=? AND folder=?",
                        (MAILBOX, FOLDER)).fetchone()[0] == updated.revision
    conn.commit()


def test_reject_initial_transition_unknown_state_and_unsupported_version(db):
    conn, _ = db
    state = initialize(conn)
    with pytest.raises(CursorStateError):
        compare_and_swap_cursor_in_transaction(
            conn, MAILBOX, FOLDER, expected_revision=0,
            new_state=CursorKind.INITIAL, cursor_url=BASE,
        )
    with pytest.raises(CursorStateError):
        compare_and_swap_cursor_in_transaction(
            conn, MAILBOX, FOLDER, expected_revision=0,
            new_state="BOGUS", cursor_url=BASE,
        )
    conn.rollback()
    state = initialize(conn)
    conn.commit()
    conn.execute("UPDATE mail_cursors SET state_version=2 WHERE mailbox=? AND folder=?",
                 (MAILBOX, FOLDER))
    with pytest.raises(UnsupportedCursorVersionError):
        load_cursor_state(conn, MAILBOX, FOLDER)


def test_mutations_require_transaction_and_do_not_commit_or_rollback(db):
    conn, path = db
    with pytest.raises(CursorTransactionRequiredError):
        initialize_cursor_in_transaction(conn, MAILBOX, FOLDER,
                                         cursor_url=BASE, last_seen="x")
    begin(conn)
    state = initialize_cursor_in_transaction(conn, MAILBOX, FOLDER,
                                             cursor_url=BASE, last_seen="x")
    assert conn.in_transaction
    check = sqlite3.connect(path)
    try:
        assert check.execute("SELECT count(*) FROM mail_cursors").fetchone()[0] == 0
    finally:
        check.close()
    conn.commit()
    check = sqlite3.connect(path)
    try:
        assert check.execute("SELECT revision FROM mail_cursors").fetchone()[0] == 0
    finally:
        check.close()

    with pytest.raises(CursorTransactionRequiredError):
        compare_and_swap_cursor_in_transaction(
            conn, MAILBOX, FOLDER, expected_revision=0,
            new_state=CursorKind.NEXT, cursor_url=BASE,
        )


def test_initialization_and_cas_rollback_and_independent_visibility(db):
    conn, path = db
    state = initialize(conn)
    observer = sqlite3.connect(path)
    try:
        assert observer.execute("SELECT count(*) FROM mail_cursors").fetchone()[0] == 0
    finally:
        observer.close()
    conn.rollback()
    assert load_cursor_state(conn, MAILBOX, FOLDER) is None

    state = initialize(conn)
    conn.commit()
    updated = advance(conn, state, CursorKind.NEXT, BASE + "?$skiptoken=opaque")
    assert updated.revision == 1
    conn.rollback()
    assert load_cursor_state(conn, MAILBOX, FOLDER).revision == 0
    observer = sqlite3.connect(path)
    try:
        assert observer.execute("SELECT revision FROM mail_cursors").fetchone()[0] == 0
    finally:
        observer.close()


def test_stale_revision_and_stale_worker_cannot_overwrite_newer_progress(db):
    conn, path = db
    initial = initialize(conn)
    conn.commit()
    first = sqlite3.connect(path)
    second = sqlite3.connect(path)
    first.row_factory = sqlite3.Row
    second.row_factory = sqlite3.Row
    try:
        winner = advance(first, initial, CursorKind.NEXT, BASE + "?$skiptoken=winner")
        first.commit()
        with pytest.raises(CursorConflictError, match="Stale Graph cursor revision"):
            advance(second, initial, CursorKind.DELTA, BASE + "?$deltatoken=stale")
        second.rollback()
        saved = load_cursor_state(second, MAILBOX, FOLDER)
        assert saved == winner
    finally:
        first.close()
        second.close()


def test_actual_independent_connection_write_contention_is_sanitized(db):
    conn, path = db
    conn.execute("PRAGMA busy_timeout=0")
    state = initialize(conn)
    conn.commit()
    writer = sqlite3.connect(path, timeout=0)
    contender = sqlite3.connect(path, timeout=0)
    writer.row_factory = sqlite3.Row
    contender.row_factory = sqlite3.Row
    try:
        begin(writer)
        writer.execute("UPDATE mail_cursors SET last_seen=last_seen WHERE mailbox=? AND folder=?",
                       (MAILBOX, FOLDER))
        begin(contender)
        with pytest.raises(CursorConflictError) as exc:
            compare_and_swap_cursor_in_transaction(
                contender, MAILBOX, FOLDER, expected_revision=0,
                new_state=CursorKind.NEXT, cursor_url=BASE + "?$skiptoken=secret-token",
            )
        assert "secret-token" not in str(exc.value)
        contender.rollback()
        writer.rollback()
    finally:
        writer.close()
        contender.close()


def test_resync_preserves_existing_email_task_and_recovery_data(db):
    conn, _ = db
    conn.execute("INSERT INTO staff(email,name,role) VALUES ('person@avemel.com','Person','staff')")
    conn.execute("INSERT INTO emails(message_id,recovery_version,recovery_state) VALUES ('synthetic',1,'PENDING')")
    email_id = conn.execute("SELECT id FROM emails WHERE message_id='synthetic'").fetchone()[0]
    conn.execute("INSERT INTO tasks(staff_email,email_id,title,created_at,due_date) "
                 "VALUES ('person@avemel.com',?,'Synthetic','2026-01-01','2026-01-02')", (email_id,))
    state = initialize(conn)
    conn.commit()
    resync = advance(conn, state, CursorKind.RESYNC, BASE + "?$skiptoken=resync")
    assert resync.state_kind is CursorKind.RESYNC and resync.revision == 1
    assert conn.execute("SELECT count(*) FROM emails").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
    assert conn.execute("SELECT recovery_state FROM emails").fetchone()[0] == "PENDING"
    conn.commit()


def test_url_validation_preserves_opaque_url_exactly_and_rejects_out_of_scope():
    valid = BASE + "?$skiptoken=A%2Fb%2Bc%3D&opaque=xyz"
    assert validate_cursor_url(valid, MAILBOX, FOLDER) == valid
    accepted_encoded = (
        "https://graph.microsoft.com/v1.0/users/admin2%40avemel.com/"
        "mailFolders/in%62ox/messages/delta?$deltatoken=opaque"
    )
    assert validate_cursor_url(accepted_encoded, MAILBOX, FOLDER) == accepted_encoded
    bad_urls = [
        BASE.replace("https://", "http://"),
        BASE.replace("graph.microsoft.com", "graph.microsoft.com.attacker.test"),
        BASE.replace("graph.microsoft.com", "graph.microsoft.com@attacker.test"),
        BASE.replace("https://", "https://user:pass@"),
        BASE + "#fragment",
        BASE.replace("graph.microsoft.com", "graph.microsoft.com:444"),
        BASE.replace("/v1.0/", "/beta/"),
        BASE.replace(MAILBOX, "other@avemel.com"),
        BASE.replace("mailFolders/inbox", "mailFolders/sentitems"),
        BASE + "messages/delta",
        BASE.replace("/users/", "/users/%2e%2e/"),
        BASE.replace("/users/", "/users/%2F/"),
        BASE.replace("/inbox/", "/in%2Fbox/"),
        BASE.replace("/inbox/", "/in%5Cbox/"),
        BASE.replace("graph.microsoft.com", "graph.microsoft.com\\attacker.test"),
        BASE + "?bad=%ZZ",
        BASE + "\r\n",
        "https://graph.microsoft.com:bad/v1.0/users/a/mailFolders/inbox/messages/delta",
        BASE + "?secret-token=opaque#",
    ]
    for candidate in bad_urls:
        with pytest.raises(CursorUrlError):
            validate_cursor_url(candidate, MAILBOX, FOLDER)


def test_url_exceptions_and_logs_never_expose_opaque_token(db, caplog):
    conn, _ = db
    token = "TOP-SECRET-OPAQUE-TOKEN"
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(CursorUrlError) as exc:
            validate_cursor_url("https://evil.test/path?token=" + token, MAILBOX, FOLDER)
        assert token not in str(exc.value)
        assert token not in caplog.text
    state = initialize(conn)
    conn.commit()
    begin(conn)
    with pytest.raises(CursorUrlError) as exc:
        compare_and_swap_cursor_in_transaction(
            conn, MAILBOX, FOLDER, expected_revision=0,
            new_state=CursorKind.NEXT,
            cursor_url="https://evil.test/path?token=" + token,
        )
    assert token not in str(exc.value)
    conn.rollback()
