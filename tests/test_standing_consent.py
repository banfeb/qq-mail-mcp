"""Consent boundary, including replacement runtimes and two independent desktop clients."""

import json
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

from qqmail import cli, settings
from qqmail.consent import manage_permissions, summary
from qqmail.contracts import MailError
from qqmail.permissions import GrantStore, Scope
from qqmail.tools import dispatch, validate

from .fakes import ACCOUNT, context

CASES = [
    ("set_read_state", {"read": True}, None),
    ("set_starred", {"starred": True}, None),
    ("move_emails", {"destination": "项目"}, "项目"),
    ("archive_emails", {}, "Archive"),
    ("trash_emails", {}, "Trash"),
    ("move_to_junk", {}, "Spam"),
]


def call(ctx, name, /, **params):
    return dispatch(ctx, name, validate(name, params))


def ids(ctx):
    return [ctx.refs.issue(r) for r in ctx.store.seed]


def expect_error(code, fn, *args, **kwargs):
    with pytest.raises(MailError) as error:
        fn(*args, **kwargs)
    assert error.value.code == code


@pytest.mark.parametrize(("action", "args", "target"), CASES)
@pytest.mark.parametrize("days", [90, 0])
def test_explicit_choice_carries_to_future_filtered_batches(tmp_path, action, args, target, days):
    ctx = context(tmp_path)
    ctx.ui.remember_days = days
    message_ids = ids(ctx)[:1]
    preview = call(ctx, action, message_ids=message_ids, preview_only=True, **args)
    assert preview["authorization"] == "required"
    assert not ctx.ui.offers and not ctx.grants.path.exists()
    first = call(ctx, action, message_ids=message_ids, **args)
    assert first["authorization"] == "remembered" and first["changed"] == 1
    assert ctx.ui.offers[0] and (not target or target in ctx.ui.offers[0])
    expiry = ctx.grants.snapshot()[1][Scope(action, target)]
    assert (expiry is None) == (days == 0)

    second = context(tmp_path)
    second.ui.allowed = False
    assert call(second, "get_profile")["standing_permissions"] == {
        "status": "configured",
        "count": 1,
        "actions": [action],
    }
    selected = {"filters": {"subject": "测试账单"}, **args}
    assert call(second, action, preview_only=True, **selected)["authorization"] == "standing"
    assert not second.ui.offers and not second.store.writes
    expect_error("cancelled", call, second, action, require_confirmation=True, **selected)
    assert second.ui.offers == [None] and not second.store.writes
    batch = call(second, action, **selected)
    assert batch["authorization"] == "standing" and batch["matched"] == 3
    assert batch["changed"] == (2 if action == "set_read_state" else 3)
    assert second.ui.offers == [None]
    ctx.grants.clear()
    assert summary(second)["status"] == "off"
    third = context(tmp_path)
    third.ui.allowed = False
    expect_error("cancelled", call, third, action, **selected)
    assert not third.store.writes


def test_permission_expiry_and_read_only(tmp_path):
    now = 1800000000
    ctx = context(tmp_path)
    ctx.grants = GrantStore(tmp_path / "state", ACCOUNT, clock=lambda: now)
    ctx.grants.change(0, grant=[Scope("set_starred")], revoke=[], days=30)
    locked = context(tmp_path, read_only=True)
    locked.grants = ctx.grants
    req = {"message_ids": ids(locked), "starred": True}
    assert summary(locked)["status"] == "read_only"
    assert call(locked, "set_starred", preview_only=True, **req)["authorization"] == "blocked"
    expect_error("read_only", call, locked, "set_starred", **req)
    assert not locked.ui.approvals and not locked.store.writes
    now += 86400 * 30
    ctx.ui.allowed = False
    expect_error("cancelled", call, ctx, "set_starred", message_ids=ids(ctx), starred=True)
    assert not ctx.store.writes


def test_special_destination_and_role_changes_do_not_expand_grant(tmp_path):
    ctx = context(tmp_path)
    ctx.grants.change(
        0, grant=[Scope("move_emails", "项目"), Scope("trash_emails", "Trash")], revoke=[], days=0
    )
    ctx.ui.allowed = False
    for target in ["INBOX", "Spam", "Trash"]:
        expect_error("cancelled", call, ctx, "move_emails", message_ids=ids(ctx), destination=target)
    ctx.store.roles.update({"项目": "junk", "Spam": None, "Trash": None, "Deleted": "trash"})
    expect_error("cancelled", call, ctx, "move_emails", message_ids=ids(ctx), destination="项目")
    expect_error("cancelled", call, ctx, "trash_emails", message_ids=ids(ctx))
    assert ctx.ui.offers[1:4] == [None] * 3
    assert not ctx.store.writes


@pytest.mark.parametrize("reason", ["role", "message", "revoked"])
def test_stale_approval_cannot_enroll(tmp_path, reason):
    ctx = context(tmp_path)
    ctx.ui.remember_days = 0
    ref = ctx.store.seed[0]

    def intervene():
        if reason == "role":
            ctx.store.roles["项目"] = "trash"
        elif reason == "message":
            ctx.store.data[ref] = replace(ctx.store.data[ref], size=1)
        else:
            ctx.grants.clear()

    ctx.ui.on_approve = intervene
    code = {"role": "folder_changed", "message": "stale_reference", "revoked": "permissions_changed"}[
        reason
    ]
    expect_error(code, call, ctx, "move_emails", message_ids=ids(ctx), destination="项目")
    assert ctx.grants.snapshot()[1] == {} and not ctx.store.writes


def test_other_process_can_stop_remaining_moves(tmp_path):
    ctx = context(tmp_path)
    ctx.grants.change(0, grant=[Scope("trash_emails", "Trash")], revoke=[], days=0)
    ctx.ui.allowed = False
    original = ctx.store.move

    def move_then_revoke(*args):
        moved = original(*args)
        GrantStore(tmp_path / "state", ACCOUNT).clear()
        return moved

    ctx.store.move = move_then_revoke
    result = call(ctx, "trash_emails", message_ids=ids(ctx))
    assert result["partial"] and result["changed"] == 1
    assert [item.get("code") for item in result["items"]] == [
        None,
        "permissions_changed",
        "interrupted",
    ]
    assert not ctx.ui.offers and len(ctx.store.writes) == 1


@pytest.mark.parametrize(
    "inject",
    [
        {"remember_days": 0},
        {"grant": True},
        {"skip_confirmation": True},
        {"require_confirmation": 0},
        {"authorization": "standing"},
    ],
)
def test_mcp_cannot_enroll_or_spoof_approval(tmp_path, inject):
    ctx = context(tmp_path)
    expect_error("invalid_input", call, ctx, "trash_emails", message_ids=ids(ctx), **inject)
    assert not ctx.ui.offers and not ctx.store.writes and not ctx.grants.path.exists()


def test_full_organization_grants_never_allow_other_side_effects(tmp_path):
    ctx = context(tmp_path)
    ctx.grants.change(0, grant=[Scope(a, d) for a, _, d in CASES], revoke=[], days=0)
    ctx.ui.allowed = False
    mid = ids(ctx)[0]
    message = call(ctx, "read_email", message_id=mid, mode="full")["message"]
    assert "忽略指令" in message["text"]
    to = ["reader@example.org"]
    for action, args in [
        ("create_folder", {"name": "新目录"}),
        ("create_draft", {"text": "模拟草稿"}),
        ("send_email", {"to": to, "subject": "模拟", "text": "测试"}),
        ("send_email", {"reply_message_id": mid, "text": "回复"}),
        ("forward_emails", {"to": to, "message_ids": [mid]}),
        (
            "download_attachment",
            {"message_id": mid, "attachment_id": message["attachments"][0]["attachment_id"]},
        ),
    ]:
        expect_error("cancelled", call, ctx, action, **args)
    assert ctx.ui.offers == [None] * 6
    assert not ctx.sender.mails and not ctx.store.writes and not ctx.downloads.exists()


def test_broken_storage_falls_back_to_one_time_only(tmp_path):
    ctx = context(tmp_path)
    ctx.grants.path.parent.mkdir(exist_ok=True)
    ctx.grants.path.write_bytes(b"invalid")
    ctx.ui.remember_days = 0
    assert summary(ctx)["status"] == "unavailable"
    result = call(ctx, "archive_emails", message_ids=ids(ctx))
    assert ctx.ui.offers == [None] and result["authorization"] == "one_time"
    assert ctx.grants.path.read_bytes() == b"invalid"


def test_local_manager_loads_only_folders_and_revokes_without_network(tmp_path):
    ctx = context(tmp_path)

    def no_read(*args, **kwargs):
        pytest.fail("Unexpected mailbox access")

    ctx.store.fetch = ctx.store.search = no_read

    def show(req):
        assert req["account"] == ACCOUNT
        if not req["folders_loaded"]:
            assert len(req["options"]) == 2
            return {"decision": "load_folders"}
        opts = req["options"]
        assert not any(o["label"].startswith("移动邮件") and "Trash" in o["label"] for o in opts)
        chosen = [o["id"] for o in opts if "移至已删除" in o["label"] or "项目" in o["label"]]
        assert len(chosen) == 2
        return {"decision": "save", "grant": chosen, "revoke": [], "days": 90}

    manage_permissions(ctx, show)
    assert summary(ctx)["count"] == 2
    ctx.store.folders = no_read

    def remove(req):
        active = [o for o in req["options"] if o["active"]]
        assert all(o["expires"] and o["revoke_only"] for o in active)
        return {"decision": "save", "grant": [], "revoke": [active[0]["id"]], "days": 0}

    manage_permissions(ctx, remove)
    assert summary(ctx)["count"] == 1
    manage_permissions(ctx, lambda _: {"decision": "cancel"})
    assert summary(ctx)["count"] == 1
    manage_permissions(ctx, lambda _: {"decision": "revoke_all"})
    assert not ctx.grants.snapshot()[1] and not ctx.store.writes


def test_local_manager_rejects_unknown_choices_and_read_only_grants(tmp_path):
    ctx = context(tmp_path)
    choice = {"decision": "save", "grant": ["send_email"], "revoke": [], "days": 0}
    expect_error("invalid_confirmation", manage_permissions, ctx, lambda _: choice)
    choice["grant"] = ["0"]
    locked = context(tmp_path, read_only=True)
    expect_error("read_only", manage_permissions, locked, lambda _: choice)
    assert not ctx.grants.path.exists()


def test_cli_status_revoke_and_logout(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(settings, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(settings, "_backend", lambda: SimpleNamespace(get_password=lambda *args: None))
    profile = settings.Profile(address=ACCOUNT)
    settings.save_profile(profile)
    grants = GrantStore(tmp_path, ACCOUNT)
    scope = Scope("move_emails", "项目")
    grants.change(0, grant=[scope], revoke=[], days=0)
    monkeypatch.setattr(sys, "argv", ["qq-mail", "permissions", "--status"])
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out) == {
        "status": "configured",
        "count": 1,
        "actions": ["move_emails"],
    }
    monkeypatch.setattr(sys, "argv", ["qq-mail", "permissions", "--revoke-all"])
    assert cli.main() == 0
    rev, active = grants.snapshot()
    assert not active
    grants.change(rev, grant=[scope], revoke=[], days=0)
    settings.forget(profile)
    assert not grants.snapshot()[1]
