"""Use per-test temporary stores only. Never inspect an installed mailbox profile."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from qqmail.contracts import MailError
from qqmail.permissions import GrantStore, Scope

_ACCOUNT = "local@example.test"
_FLAG = Scope("set_starred")
_TRASH = Scope("trash_emails", "已删除")


@pytest.mark.parametrize(
    "action, destination",
    [
        ("send_email", None),
        ("send_draft", "Drafts"),
        ("forward_emails", "Sent"),
        ("permanent_delete", "已删除"),
        ("create_draft", "Drafts"),
        ("download_attachment", None),
        ("create_folder", "New"),
        ("set_read_state", "INBOX"),
        ("set_starred", ""),
        ("move_emails", None),
        ("archive_emails", " "),
        ("trash_emails", "*"),
        ("move_to_junk", "%"),
        ("move_emails", "a\nb"),
        ("move_emails", "隐藏\u202e"),
        ("move_emails", "中" * 180),
        ("move_emails", 5),
        (None, None),
    ],
)
def test_scope_requires_known_operation_and_concrete_folder(action, destination):
    with pytest.raises(ValueError):
        Scope(action, destination)


def test_missing_store_is_unprivileged_and_read_only(tmp_path):
    path = tmp_path / "not created"
    assert GrantStore(path, _ACCOUNT).snapshot() == (0, {})
    assert not path.exists()


def test_precise_grants_are_persisted_per_account_and_exact_destination(tmp_path):
    path = tmp_path / "本地 #1 %20"
    scopes = [
        _FLAG,
        Scope("set_read_state"),
        Scope("move_emails", "Bills"),
        Scope("archive_emails", "归档"),
        Scope("move_to_junk", "垃圾箱"),
        _TRASH,
    ]
    first = GrantStore(path, _ACCOUNT)
    revision = first.change(0, grant=scopes, revoke=[], days=0)
    other = GrantStore(path, "different@example.test")
    assert other.snapshot() == (0, {})
    other.change(0, grant=[_TRASH], revoke=[], days=0)
    second = GrantStore(path, _ACCOUNT.upper())
    assert second.snapshot() == (revision, dict.fromkeys(scopes))
    active = second.snapshot()[1]
    assert Scope("move_emails", "bills") not in active
    assert Scope("move_emails", "已删除") not in active
    assert Scope("trash_emails", "其他") not in active
    second.clear()
    assert first.snapshot() == (revision + 1, {})
    assert other.snapshot() == (1, {_TRASH: None})
    assert _ACCOUNT.encode() not in (path / "permissions.db").read_bytes()


@pytest.mark.parametrize("days", [30, 90, 365])
def test_expiry_boundary_regrant_and_no_implicit_extension(tmp_path, days):
    now = 1_000_000
    expiry = now + days * 86400
    store = GrantStore(tmp_path, _ACCOUNT, clock=lambda: now)
    revision = store.change(0, grant=[_FLAG], revoke=[], days=days)
    now = expiry - 1
    revision = store.change(revision, grant=[_FLAG, _TRASH], revoke=[], days=0)
    assert store.snapshot() == (revision, {_FLAG: expiry, _TRASH: None})
    now = expiry
    assert store.snapshot() == (revision, {_TRASH: None})
    revision = store.change(revision, grant=[_FLAG], revoke=[_TRASH], days=0)
    assert store.snapshot() == (revision, {_FLAG: None})


def test_clear_on_empty_invalidates_all_open_dialogs(tmp_path):
    old = GrantStore(tmp_path, _ACCOUNT)
    revision, _ = old.snapshot()
    GrantStore(tmp_path, _ACCOUNT).clear()
    with pytest.raises(MailError) as problem:
        old.change(revision, grant=[_FLAG], revoke=[], days=0)
    assert problem.value.code == "permissions_changed"
    assert old.snapshot() == (1, {})


def test_only_one_concurrent_update_can_succeed(tmp_path):
    gate = Barrier(2, timeout=8)

    def write(scope):
        store = GrantStore(tmp_path, _ACCOUNT)
        revision, _ = store.snapshot()
        gate.wait()
        try:
            store.change(revision, grant=[scope], revoke=[], days=0)
        except MailError as problem:
            assert problem.code == "permissions_changed"
            return None
        return scope

    with ThreadPoolExecutor(max_workers=2) as workers:
        successful = [s for s in workers.map(write, [_FLAG, _TRASH]) if s]
    assert len(successful) == 1
    assert GrantStore(tmp_path, _ACCOUNT).snapshot() == (1, {successful[0]: None})


@pytest.mark.parametrize(
    "revision,grant,revoke,days",
    [
        (False, [_FLAG], [], 0),
        (-1, [_FLAG], [], 0),
        (0, [_FLAG], [], False),
        (0, [_FLAG], [], None),
        (0, [_FLAG], [], 30.0),
        (0, [_FLAG], [], "30"),
        (0, [_FLAG], [], 1),
        (0, [_FLAG], [], -1),
        (0, [_FLAG], [], 366),
        (0, [_FLAG], [_FLAG], 30),
        (0, [_FLAG, _FLAG], [], 30),
        (0, ["set_starred"], [], 30),
        (0, [_FLAG], [None], 30),
    ],
)
def test_invalid_changes_cannot_create_grants(tmp_path, revision, grant, revoke, days):
    store = GrantStore(tmp_path, _ACCOUNT)
    with pytest.raises(ValueError):
        store.change(revision, grant=grant, revoke=revoke, days=days)
    assert store.snapshot() == (0, {})


@pytest.mark.parametrize(
    "invalid",
    [
        "not JSON",
        "{}",
        "[[1,2,3]]",
        '[["send_email",null,1,0]]',
        '[["set_starred",null,1,true]]',
        '[["set_starred",null,"199",90]]',
        '[["set_starred",null,201,90]]',
        '[["set_starred",null,1,0],["set_starred",null,1,0]]',
        '[["set_starred",null,1,0],["move_emails","*",1,0]]',
    ],
)
def test_invalid_records_cannot_partially_authorize(tmp_path, invalid):
    store = GrantStore(tmp_path, _ACCOUNT, clock=lambda: 200)
    store.change(0, grant=[_FLAG], revoke=[], days=0)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE accounts SET grants=?", (invalid,))
    with pytest.raises(MailError) as problem:
        store.snapshot()
    assert problem.value.code == "permissions_unavailable"
    assert invalid not in str(problem.value)


@pytest.mark.parametrize("fault", ["schema", "other_file", "future_version", "directory"])
def test_database_failures_do_not_reveal_details_or_overwrite_data(tmp_path, fault):
    store = GrantStore(tmp_path, _ACCOUNT)
    marker = "PRIVATE_STATE_VALUE"
    if fault == "directory":
        store.path.mkdir()
    elif fault == "other_file":
        store.path.write_bytes(marker.encode())
    else:
        with closing(sqlite3.connect(store.path)) as db, db:
            if fault == "schema":
                db.execute(f"CREATE TABLE {marker} (value)")
            else:
                db.execute("PRAGMA user_version=99")
    before = None if store.path.is_dir() else store.path.read_bytes()
    for action in (
        store.snapshot,
        store.clear,
        lambda: store.change(0, grant=[_FLAG], revoke=[], days=0),
    ):
        with pytest.raises(MailError) as problem:
            action()
        assert problem.value.code == "permissions_unavailable"
        assert marker not in str(problem.value)
        assert str(tmp_path) not in str(problem.value)
    if before is not None:
        assert store.path.read_bytes() == before
