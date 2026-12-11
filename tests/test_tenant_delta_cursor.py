"""Permanent offline tests for tenant-scoped Graph delta cursor interfaces."""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import FrozenInstanceError

import pytest

from mailtracker.db import connect
from mailtracker.graph_delta_cursor import (
    CursorConflictError,
    CursorKind,
    CursorStateError,
    CursorTransactionRequiredError,
    CursorUrlError,
    TenantCursorState,
    UnsupportedCursorVersionError,
    compare_and_swap_tenant_cursor_in_transaction,
    initialize_tenant_cursor_in_transaction,
    load_cursor_state,
    load_tenant_cursor_state,
)


TENANT_A = "A0B1C2D3-E4F5-4678-9ABC-DEF012345678"
TENANT_A_CANONICAL = TENANT_A.lower()
TENANT_B = "11111111-2222-4333-8444-555555555555"
MAILBOX = "shared@example.test"
FOLDER = "inbox"
CUTOFF = "2026-05-06T07:08:09Z"
BASE_URL = (
    "https://graph.microsoft.com/v1.0/users/shared@example.test/"
    "mailFolders/inbox/messages/delta"
)


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "tenant-cursor.sqlite3"
    conn = connect(str(path))
    conn.commit()
    try:
        yield conn, path
    finally:
        conn.close()
        check = sqlite3.connect(str(path))
        try:
            integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
            foreign_keys = check.execute("PRAGMA foreign_key_check").fetchall()
            print(f"TENANT_CURSOR_DB_CHECK path={path} integrity={integrity} fk={len(foreign_keys)}")
            assert integrity == "ok"
            assert foreign_keys == []
        finally:
            check.close()


def _begin(conn):
    if not conn.in_transaction:
        conn.execute("BEGIN")


def _url(mailbox=MAILBOX, folder=FOLDER, token=None):
    result = (
        f"https://graph.microsoft.com/v1.0/users/{mailbox}/"
        f"mailFolders/{folder}/messages/delta"
    )
    return result if token is None else f"{result}?$deltatoken={token}"


def _initialize(conn, tenant=TENANT_A, mailbox=MAILBOX, folder=FOLDER,
                cutoff=CUTOFF, cursor_url=None):
    _begin(conn)
    return initialize_tenant_cursor_in_transaction(
        conn, tenant, mailbox, folder,
        cursor_url=cursor_url or _url(mailbox, folder),
        initial_cutoff_utc=cutoff,
    )


def _cas(conn, state, target, *, tenant=None, cursor_url=None, expected_revision=None):
    _begin(conn)
    return compare_and_swap_tenant_cursor_in_transaction(
        conn, tenant or state.tenant_id, state.mailbox, state.folder,
        expected_revision=state.revision if expected_revision is None else expected_revision,
        new_state=target,
        cursor_url=cursor_url or _url(state.mailbox, state.folder, state.revision),
    )


def _chain_text(exc):
    parts = []
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        parts.append(str(current))
        current = current.__cause__ or current.__context__
    return "\n".join(parts)


@pytest.mark.parametrize("tenant,expected", [
    (TENANT_A, TENANT_A_CANONICAL),
    (TENANT_A_CANONICAL, TENANT_A_CANONICAL),
    ("{A0B1C2D3-E4F5-4678-9ABC-DEF012345678}", TENANT_A_CANONICAL),
])
def test_tenant_uuid_is_normalized_and_state_is_frozen(database, tenant, expected):
    conn, _ = database
    state = _initialize(conn, tenant=tenant)
    assert state.tenant_id == expected
    assert isinstance(state, TenantCursorState)
    with pytest.raises(FrozenInstanceError):
        state.revision = 100


@pytest.mark.parametrize("tenant", [None, "", " ", "not-a-uuid", "00000000-0000-0000-0000-000000000000"])
def test_missing_or_invalid_tenant_identifiers_are_rejected(database, tenant):
    conn, _ = database
    with pytest.raises(CursorStateError):
        load_tenant_cursor_state(conn, tenant, MAILBOX, FOLDER)
    _begin(conn)
    with pytest.raises(CursorStateError):
        initialize_tenant_cursor_in_transaction(
            conn, tenant, MAILBOX, FOLDER, cursor_url=BASE_URL,
            initial_cutoff_utc=CUTOFF,
        )
    conn.rollback()


def test_same_mailbox_folder_isolated_by_tenant_and_url_does_not_supply_tenant(database):
    conn, _ = database
    state_a = _initialize(conn, tenant=TENANT_A, cursor_url=BASE_URL + "?$deltatoken=opaque-A")
    conn.commit()
    state_b = _initialize(conn, tenant=TENANT_B, cursor_url=BASE_URL + "?$deltatoken=opaque-B")
    conn.commit()
    assert state_a.tenant_id != state_b.tenant_id
    assert load_tenant_cursor_state(conn, TENANT_A, MAILBOX, FOLDER) == state_a
    assert load_tenant_cursor_state(conn, TENANT_B, MAILBOX, FOLDER) == state_b
    assert state_a.cursor_url.startswith(BASE_URL) and state_b.cursor_url.startswith(BASE_URL)


def test_mailbox_and_folder_are_independent_cursor_keys(database):
    conn, _ = database
    a = _initialize(conn, mailbox="one@example.test", folder="inbox",
                    cursor_url=_url("one@example.test", "inbox"))
    conn.commit()
    b = _initialize(conn, mailbox="one@example.test", folder="sentitems",
                    cursor_url=_url("one@example.test", "sentitems"))
    conn.commit()
    c = _initialize(conn, mailbox="two@example.test", folder="inbox",
                    cursor_url=_url("two@example.test", "inbox"))
    conn.commit()
    assert len({(x.tenant_id, x.mailbox, x.folder) for x in (a, b, c)}) == 3
    assert load_tenant_cursor_state(conn, TENANT_A, "one@example.test", "sentitems") == b


def test_tenant_cursor_never_falls_back_to_or_converts_legacy_cursor(database):
    conn, _ = database
    conn.execute("INSERT INTO mail_cursors(mailbox,folder,last_seen) VALUES(?,?,?)",
                 (MAILBOX, FOLDER, "legacy-timestamp"))
    conn.commit()
    assert load_tenant_cursor_state(conn, TENANT_A, MAILBOX, FOLDER) is None
    state = _initialize(conn)
    conn.commit()
    assert state.state_kind is CursorKind.INITIAL
    assert load_cursor_state(conn, MAILBOX, FOLDER).last_seen == "legacy-timestamp"
    assert conn.execute("SELECT count(*) FROM graph_delta_cursors").fetchone()[0] == 1


def test_cross_tenant_cas_updates_only_explicit_tenant(database):
    conn, _ = database
    a = _initialize(conn, tenant=TENANT_A)
    conn.commit()
    b = _initialize(conn, tenant=TENANT_B)
    conn.commit()
    updated = _cas(conn, a, CursorKind.NEXT, tenant=TENANT_A)
    conn.commit()
    assert updated.revision == 1
    assert load_tenant_cursor_state(conn, TENANT_B, MAILBOX, FOLDER) == b
    with pytest.raises(CursorConflictError):
        _cas(conn, a, CursorKind.DELTA, tenant="22222222-3333-4444-8555-666666666666")
    conn.rollback()


def test_initialization_values_and_caller_transaction_visibility(database):
    conn, path = database
    state = _initialize(conn)
    assert state.state_kind is CursorKind.INITIAL
    assert state.revision == state.resync_generation == 0
    assert state.initial_cutoff_utc == state.active_cycle_cutoff_utc == CUTOFF
    assert conn.in_transaction
    observer = sqlite3.connect(str(path))
    try:
        assert observer.execute("SELECT count(*) FROM graph_delta_cursors").fetchone()[0] == 0
    finally:
        observer.close()
    conn.commit()
    observer = sqlite3.connect(str(path))
    try:
        row = observer.execute(
            "SELECT tenant_id,revision,initial_cutoff_utc,active_cycle_cutoff_utc "
            "FROM graph_delta_cursors"
        ).fetchone()
        assert row == (TENANT_A_CANONICAL, 0, CUTOFF, CUTOFF)
    finally:
        observer.close()


@pytest.mark.parametrize("cutoff", [
    "2026-02-30T00:00:00Z", "2026-01-01 00:00:00Z", "2026-01-01T00:00:00+00:00", "bad",
])
def test_initialization_rejects_noncanonical_or_impossible_cutoffs(database, cutoff):
    conn, _ = database
    with pytest.raises(CursorStateError):
        _initialize(conn, cutoff=cutoff)
    assert conn.in_transaction  # transaction ownership remains with the caller
    assert conn.execute("SELECT count(*) FROM graph_delta_cursors").fetchone()[0] == 0
    conn.rollback()


def test_duplicate_initialization_fails_without_mutating_existing_cursor(database):
    conn, _ = database
    original = _initialize(conn, cursor_url=BASE_URL + "?$deltatoken=original")
    conn.commit()
    _begin(conn)
    with pytest.raises(CursorConflictError):
        initialize_tenant_cursor_in_transaction(
            conn, TENANT_A, MAILBOX, FOLDER,
            cursor_url=BASE_URL + "?$deltatoken=replacement",
            initial_cutoff_utc=CUTOFF,
        )
    assert load_tenant_cursor_state(conn, TENANT_A, MAILBOX, FOLDER) == original
    conn.rollback()


def test_initialization_and_cas_rollback_with_no_internal_transaction_control(database):
    conn, _ = database
    with pytest.raises(CursorTransactionRequiredError):
        initialize_tenant_cursor_in_transaction(
            conn, TENANT_A, MAILBOX, FOLDER, cursor_url=BASE_URL,
            initial_cutoff_utc=CUTOFF,
        )
    _begin(conn)
    state = initialize_tenant_cursor_in_transaction(
        conn, TENANT_A, MAILBOX, FOLDER, cursor_url=BASE_URL,
        initial_cutoff_utc=CUTOFF,
    )
    assert conn.in_transaction
    conn.rollback()
    assert load_tenant_cursor_state(conn, TENANT_A, MAILBOX, FOLDER) is None

    state = _initialize(conn)
    conn.commit()
    with pytest.raises(CursorTransactionRequiredError):
        compare_and_swap_tenant_cursor_in_transaction(
            conn, TENANT_A, MAILBOX, FOLDER, expected_revision=0,
            new_state=CursorKind.NEXT, cursor_url=BASE_URL,
        )
    assert load_tenant_cursor_state(conn, TENANT_A, MAILBOX, FOLDER) == state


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
def test_supported_transitions_increment_revision_once_and_preserve_cutoffs(database, start, target):
    conn, _ = database
    state = _initialize(conn)
    if start is not CursorKind.INITIAL:
        state = _cas(conn, state, start)
    prior_revision = state.revision
    prior_generation = state.resync_generation
    updated = _cas(conn, state, target)
    assert updated.revision == prior_revision + 1
    expected_generation = prior_generation + int(
        target is CursorKind.RESYNC and state.state_kind is not CursorKind.RESYNC
    )
    assert updated.resync_generation == expected_generation
    assert updated.initial_cutoff_utc == updated.active_cycle_cutoff_utc == CUTOFF
    conn.commit()


def test_stale_revision_is_rejected_without_overwriting_newer_state(database):
    conn, path = database
    old = _initialize(conn)
    conn.commit()
    first = connect(str(path))
    second = connect(str(path))
    try:
        first.execute("BEGIN")
        winner = _cas(first, old, CursorKind.NEXT)
        first.commit()
        second.execute("BEGIN")
        with pytest.raises(CursorConflictError, match="Stale tenant cursor revision"):
            _cas(second, old, CursorKind.DELTA)
        second.rollback()
        assert load_tenant_cursor_state(second, TENANT_A, MAILBOX, FOLDER) == winner
    finally:
        first.close()
        second.close()


def test_independent_connection_write_contention_is_reported(database):
    conn, path = database
    state = _initialize(conn)
    conn.commit()
    writer = connect(str(path))
    contender = connect(str(path))
    writer.execute("PRAGMA busy_timeout=0")
    contender.execute("PRAGMA busy_timeout=0")
    try:
        writer.execute("BEGIN IMMEDIATE")
        contender.execute("BEGIN")
        with pytest.raises(CursorConflictError):
            _cas(contender, state, CursorKind.NEXT)
        contender.rollback()
        writer.rollback()
    finally:
        writer.close()
        contender.close()


def test_failed_cas_rolls_back_associated_email_write(database):
    conn, _ = database
    state = _initialize(conn)
    conn.commit()
    conn.execute("BEGIN")
    conn.execute("INSERT INTO emails(message_id,subject) VALUES(?,?)",
                 ("synthetic-rollback@example.test", "should rollback"))
    with pytest.raises(CursorConflictError):
        compare_and_swap_tenant_cursor_in_transaction(
            conn, TENANT_A, MAILBOX, FOLDER, expected_revision=99,
            new_state=CursorKind.NEXT, cursor_url=BASE_URL,
        )
    conn.rollback()
    assert conn.execute(
        "SELECT count(*) FROM emails WHERE message_id='synthetic-rollback@example.test'"
    ).fetchone()[0] == 0
    assert load_tenant_cursor_state(conn, TENANT_A, MAILBOX, FOLDER) == state


def test_invalid_transition_and_malformed_persisted_state_are_rejected(database):
    conn, _ = database
    state = _initialize(conn)
    with pytest.raises(CursorStateError):
        _cas(conn, state, "UNSUPPORTED")
    with pytest.raises(CursorStateError):
        _cas(conn, state, CursorKind.INITIAL)
    conn.rollback()

    state = _initialize(conn)
    conn.commit()
    conn.execute("PRAGMA ignore_check_constraints=ON")
    conn.execute("UPDATE graph_delta_cursors SET state_version=2 WHERE tenant_id=?",
                 (TENANT_A_CANONICAL,))
    conn.commit()
    with pytest.raises(UnsupportedCursorVersionError):
        load_tenant_cursor_state(conn, TENANT_A, MAILBOX, FOLDER)
    conn.execute("UPDATE graph_delta_cursors SET state_version=1,state_kind='BROKEN' WHERE tenant_id=?",
                 (TENANT_A_CANONICAL,))
    conn.commit()
    with pytest.raises(CursorStateError):
        load_tenant_cursor_state(conn, TENANT_A, MAILBOX, FOLDER)
    conn.execute("UPDATE graph_delta_cursors SET state_kind='INITIAL' WHERE tenant_id=?",
                 (TENANT_A_CANONICAL,))
    conn.commit()
    conn.execute("PRAGMA ignore_check_constraints=OFF")


def test_pagination_database_reopen_and_exact_opaque_url_persistence(database):
    conn, path = database
    opaque = BASE_URL + "?$skiptoken=A%2Fb%2Bc%3D&delta=opaque"
    state = _initialize(conn, cursor_url=opaque)
    conn.commit()
    conn.close()
    reopened = connect(str(path))
    try:
        loaded = load_tenant_cursor_state(reopened, TENANT_A, MAILBOX, FOLDER)
        assert loaded.cursor_url == opaque
        assert loaded.initial_cutoff_utc == loaded.active_cycle_cutoff_utc == CUTOFF
        next_url = BASE_URL + "?$skiptoken=next-token"
        reopened.execute("BEGIN")
        page = _cas(reopened, loaded, CursorKind.NEXT, cursor_url=next_url)
        reopened.commit()
        assert page.cursor_url == next_url
        assert page.initial_cutoff_utc == page.active_cycle_cutoff_utc == CUTOFF
        again = load_tenant_cursor_state(reopened, TENANT_A, MAILBOX, FOLDER)
        assert again == page
    finally:
        reopened.close()


def test_resync_generation_cycle_rules_and_cutoffs(database):
    conn, _ = database
    state = _initialize(conn)
    first = _cas(conn, state, CursorKind.RESYNC)
    assert first.revision == 1 and first.resync_generation == 1
    assert first.initial_cutoff_utc == first.active_cycle_cutoff_utc == CUTOFF
    repeated = _cas(conn, first, CursorKind.RESYNC)
    assert repeated.revision == 2 and repeated.resync_generation == 1
    left = _cas(conn, repeated, CursorKind.DELTA)
    second_cycle = _cas(conn, left, CursorKind.RESYNC)
    assert second_cycle.revision == 4 and second_cycle.resync_generation == 2
    assert second_cycle.initial_cutoff_utc == second_cycle.active_cycle_cutoff_utc == CUTOFF


def test_resync_does_not_delete_email_task_quarantine_or_source_records(database):
    conn, _ = database
    conn.execute("INSERT INTO staff(email,name,role) VALUES('owner@example.test','Owner','staff')")
    email_id = conn.execute(
        "INSERT INTO emails(message_id,subject,recovery_version,recovery_state) "
        "VALUES('source@example.test','Synthetic',1,'PENDING')"
    ).lastrowid
    conn.execute(
        "INSERT INTO tasks(staff_email,email_id,title,created_at,due_date) "
        "VALUES('owner@example.test',?,'Synthetic task',?,?)",
        (email_id, CUTOFF, "2026-05-07"),
    )
    quarantine_id = conn.execute(
        "INSERT INTO email_quarantine(tenant,mailbox,folder,graph_item_id,error_code,first_seen_at,last_seen_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (TENANT_A_CANONICAL, MAILBOX, FOLDER, "quarantine-item", "MIME_PARSE_FAILED", CUTOFF, CUTOFF),
    ).lastrowid
    conn.execute(
        "INSERT INTO source_messages(tenant,mailbox,folder,graph_item_id,quarantine_id,status,observed_at,updated_at) "
        "VALUES(?,?,?,?,?,'QUARANTINED',?,?)",
        (TENANT_A_CANONICAL, MAILBOX, FOLDER, "quarantine-item", quarantine_id, CUTOFF, CUTOFF),
    )
    state = _initialize(conn)
    conn.commit()
    updated = _cas(conn, state, CursorKind.RESYNC)
    assert updated.resync_generation == 1
    assert conn.execute("SELECT count(*) FROM emails").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM email_quarantine").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM source_messages").fetchone()[0] == 1


@pytest.mark.parametrize("bad_url", [
    BASE_URL.replace("https://", "http://"),
    BASE_URL.replace("graph.microsoft.com", "graph.microsoft.com.attacker.test"),
    BASE_URL.replace("graph.microsoft.com", "graph.microsoft.com@attacker.test"),
    BASE_URL.replace("https://", "https://user:pass@"),
    BASE_URL + "#fragment",
    BASE_URL.replace("graph.microsoft.com", "graph.microsoft.com:444"),
    BASE_URL.replace("/v1.0/", "/beta/"),
    BASE_URL.replace("shared@example.test", "other@example.test"),
    BASE_URL.replace("mailFolders/inbox", "mailFolders/sentitems"),
    BASE_URL.replace("/users/", "/users/%2e%2e/"),
    BASE_URL.replace("/users/", "/users/%2F/"),
    BASE_URL.replace("/inbox/", "/in%2Fbox/"),
    BASE_URL.replace("/inbox/", "/in%5Cbox/"),
    BASE_URL + "?bad=%ZZ",
    BASE_URL + "\r\n",
    "https://graph.microsoft.com:bad/v1.0/users/shared@example.test/mailFolders/inbox/messages/delta",
])
def test_initialization_rejects_out_of_scope_or_malformed_urls(database, bad_url):
    conn, _ = database
    with pytest.raises(CursorUrlError):
        _initialize(conn, cursor_url=bad_url)
    assert conn.execute("SELECT count(*) FROM graph_delta_cursors").fetchone()[0] == 0


def test_invalid_persisted_url_is_rejected_before_return(database):
    conn, _ = database
    _initialize(conn)
    conn.commit()
    conn.execute("UPDATE graph_delta_cursors SET cursor_url=?", ("https://evil.test/path?token=opaque-secret",))
    conn.commit()
    with pytest.raises(CursorUrlError):
        load_tenant_cursor_state(conn, TENANT_A, MAILBOX, FOLDER)
    conn.execute("UPDATE graph_delta_cursors SET cursor_url=?", (BASE_URL,))


def test_opaque_tokens_are_redacted_from_reprs_exceptions_chains_and_logs(database, caplog):
    conn, _ = database
    token = "CURSOR-TOKEN-DO-NOT-LOG"
    state = _initialize(conn, cursor_url=BASE_URL + "?$deltatoken=" + token)
    legacy = load_cursor_state  # ensure the legacy representation contract is tested below
    assert token not in repr(state)
    assert "<redacted>" in repr(state)
    conn.commit()
    legacy_url = BASE_URL.replace(MAILBOX, "legacy@example.test") + "?$deltatoken=" + token
    conn.execute(
        "INSERT INTO mail_cursors(mailbox,folder,last_seen,state_version,state_kind,cursor_url,revision) "
        "VALUES(?,?,?,?,?,?,?)",
        ("legacy@example.test", "inbox", CUTOFF, 1, "DELTA", legacy_url, 1),
    )
    old_state = legacy(conn, "legacy@example.test", "inbox")
    assert token not in repr(old_state)
    assert "<redacted>" in repr(old_state)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(CursorUrlError) as caught:
            _initialize(conn, tenant=TENANT_B, cursor_url="https://graph.microsoft.com:bad/v1.0/users/shared@example.test/mailFolders/inbox/messages/delta?token=" + token)
    assert token not in str(caught.value)
    assert token not in _chain_text(caught.value)
    assert token not in caplog.text
    assert "<redacted>" in repr(state)


def test_tenant_identity_comes_from_explicit_caller_context_not_graph_url(database):
    conn, _ = database
    a = _initialize(conn, tenant=TENANT_A, cursor_url=BASE_URL)
    conn.commit()
    b = _initialize(conn, tenant=TENANT_B, cursor_url=BASE_URL)
    conn.commit()
    assert a.cursor_url == b.cursor_url == BASE_URL
    assert a.tenant_id == TENANT_A_CANONICAL
    assert b.tenant_id == TENANT_B
    assert load_tenant_cursor_state(conn, TENANT_A, MAILBOX, FOLDER).tenant_id == TENANT_A_CANONICAL
    assert load_tenant_cursor_state(conn, TENANT_B, MAILBOX, FOLDER).tenant_id == TENANT_B
