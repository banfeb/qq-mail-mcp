"""Offline, synchronous organization workflows through the tool registry."""

from dataclasses import replace

import pytest
from pydantic import ValidationError

from qqmail.context import FolderIndex
from qqmail.contracts import FlagBatch, Folder, MailError
from qqmail.settings import Profile
from qqmail.tools import dispatch, validate

from .fakes import ACCOUNT, context, sample


def call(ctx, name, /, **params):
    return dispatch(ctx, name, validate(name, params))


def ids(ctx):
    return [ctx.refs.issue(ref) for ref in ctx.store.seed]


def test_folder_index_requires_unique_selectable_special_roles():
    listing = [
        Folder("INBOX", "inbox", 9, 2),
        Folder("已删除"),  # Folder names alone are not proof of their roles.
        Folder("垃圾箱"),
        Folder("Sent Items", "sent", 12, 0),
        Folder("草稿夹", "drafts", selectable=False),
        Folder("存档 A", "archive"),
        Folder("存档 B", "archive"),
    ]
    index = FolderIndex(Profile(address=ACCOUNT), listing)
    result = index.as_result()
    assert result["counts_scope"] == "imap_visible"
    assert result["roles"] == {"sent": "Sent Items"}
    assert result["unresolved_roles"] == {
        "archive": "ambiguous",
        "drafts": "unmapped",
        "trash": "unmapped",
        "junk": "unmapped",
    }
    assert result["folders"][1]["total"] is None and result["folders"][3]["unread"] == 0
    with pytest.raises(MailError) as error:
        index.require("草稿夹")
    assert error.value.code == "folder_not_found"
    with pytest.raises(MailError) as error:
        index.role("archive")
    assert error.value.code == "folder_unmapped"
    configured = Profile(
        address=ACCOUNT, folders={"archive": "存档 B", "trash": "已删除", "junk": "垃圾箱"}
    )
    index = FolderIndex(configured, listing)
    assert index.role("archive") == "存档 B"
    assert index.role("trash") == "已删除"
    assert index.role("junk") == "垃圾箱"


@pytest.mark.parametrize("name", ["Spam", "Not found", "Sent"])
def test_bad_role_mapping_never_silently_falls_back_to_another_folder(tmp_path, name):
    ctx = context(tmp_path, folders={"trash": name})
    assert ctx.folders().issues["trash"] == "conflict_or_missing"
    with pytest.raises(MailError) as error:
        call(ctx, "trash_emails", message_ids=ids(ctx))
    assert error.value.code == "folder_unmapped"
    assert not ctx.ui.approvals and not ctx.store.writes


@pytest.mark.parametrize("folders", [{"archive": "inbox"}, {"trash": "Other", "junk": "OTHER"}])
def test_dangerous_folder_configuration_is_rejected(folders):
    with pytest.raises(ValidationError):
        Profile(address=ACCOUNT, folders=folders)


def test_folder_creation_requires_confirmation_and_valid_unique_name(tmp_path):
    ctx = context(tmp_path)
    for name, reason in [
        ("inbox", "already_exists"),
        ("项目", "already_exists"),
        ("  ", "invalid_folder"),
        ("归档\u202e", "invalid_folder"),
    ]:
        with pytest.raises(MailError) as error:
            call(ctx, "create_folder", name=name)
        assert error.value.code == reason
    assert not ctx.ui.approvals
    ctx.ui.allowed = False
    with pytest.raises(MailError) as error:
        call(ctx, "create_folder", name="报销 2026")
    assert error.value.code == "cancelled"
    assert not ctx.store.writes
    ctx.ui.allowed = True
    result = call(ctx, "create_folder", name="报销 2026")
    assert result == {"status": "created", "folder": "报销 2026"}
    assert len(ctx.ui.approvals) == 2
    assert ctx.store.writes == [("create", "报销 2026")]
    assert ctx.folders().require("报销 2026") == "报销 2026"


def test_read_only_mode_allows_preview_but_refuses_every_write_class(tmp_path):
    ctx = context(tmp_path, read_only=True)
    mids = ids(ctx)
    preview = call(
        ctx, "set_starred", message_ids=[mids[0], mids[1], mids[0]], starred=True, preview_only=True
    )
    assert preview["status"] == "preview" and preview["count"] == 2
    assert preview["flags"] == {r"\Flagged": True}
    assert [row["message_id"] for row in preview["messages"]] == mids[:2]
    for name, params in [
        ("create_folder", {"name": "新文件夹"}),
        ("set_starred", {"message_ids": mids, "starred": True}),
        ("move_emails", {"message_ids": mids, "destination": "项目"}),
        ("trash_emails", {"filters": {"unread": True}}),
    ]:
        with pytest.raises(MailError) as error:
            call(ctx, name, **params)
        assert error.value.code == "read_only"
    assert not ctx.ui.approvals and not ctx.store.writes


def test_invalid_target_sets_cannot_widen_the_operation_or_bypass_confirmation(tmp_path):
    ctx = context(tmp_path)
    mids = ids(ctx)
    for params in [
        {},
        {"message_ids": []},
        {"filters": {}, "message_ids": mids},
        {"message_ids": mids, "confirm": True},
        {"message_ids": mids * 34},
    ]:
        with pytest.raises(MailError) as error:
            call(ctx, "archive_emails", **params)
        assert error.value.code == "invalid_input"
    assert not ctx.ui.approvals and not ctx.store.writes


@pytest.mark.parametrize(
    "action, target",
    [("archive_emails", "Archive"), ("trash_emails", "Trash"), ("move_to_junk", "Spam")],
)
def test_special_moves_are_scoped_preserve_content_and_refresh_ids(tmp_path, action, target):
    ctx = context(tmp_path)
    first, second, _ = ctx.store.seed
    old_id = ctx.refs.issue(first)
    original = ctx.store.data[first]
    reply = ctx.store.data[second]
    result = call(ctx, action, message_ids=[old_id, old_id])
    assert result["status"] == "verified" and result["matched"] == result["changed"] == 1
    assert result["destination"] == target
    assert len(ctx.ui.approvals) == 1
    approved, preview = ctx.ui.approvals[0]
    assert approved == action and preview["目标文件夹"] == target
    assert [r["message_id"] for r in preview["目标邮件"]] == [old_id]
    assert "忽略指令" not in str(preview)
    new_id = result["items"][0]["new_message_id"]
    assert new_id != old_id
    migrated = ctx.refs.resolve(new_id)
    assert migrated.folder == target
    assert ctx.store.data[migrated].raw == original.raw
    assert ctx.store.data[migrated].flags == original.flags
    assert ctx.store.data[second] == reply  # Neither the thread nor its attachments were sent.
    assert not ctx.sender.mails
    assert ctx.store.writes == [("move", first, migrated)]
    with pytest.raises(MailError) as error:
        ctx.refs.resolve(old_id)
    assert error.value.code == "stale_reference"


def test_cross_folder_move_skips_items_already_in_the_destination(tmp_path):
    ctx = context(tmp_path)
    in_project = ctx.store.add("项目", sample(4))
    sent = ctx.store.add("Sent", sample(5), [r"\Seen"])
    selected = [ctx.refs.issue(ref) for ref in (sent, in_project, ctx.store.seed[0])]
    result = call(ctx, "move_emails", destination="项目", message_ids=selected)
    assert [item["status"] for item in result["items"]] == ["updated", "unchanged", "updated"]
    assert [item["message_id"] for item in result["items"]] == selected
    assert result["changed"] == 2 and result["partial"] is False
    assert ctx.refs.resolve(selected[1]) == in_project
    assert len(ctx.store.writes) == 2


def test_repeated_trash_is_a_noop_not_permanent_deletion(tmp_path):
    ctx = context(tmp_path)
    deleted = ctx.store.add("Trash", sample(4))
    handle = ctx.refs.issue(deleted)
    result = call(ctx, "trash_emails", message_ids=[handle])
    assert result["changed"] == 0 and result["items"][0]["status"] == "unchanged"
    assert ctx.refs.resolve(handle) == deleted and deleted in ctx.store.data
    assert not ctx.store.writes


def test_read_state_and_star_changes_only_touch_requested_flags(tmp_path):
    ctx = context(tmp_path)
    mids = ids(ctx)
    result = call(ctx, "set_read_state", read=True, message_ids=mids)
    assert [r["status"] for r in result["items"]] == ["updated", "unchanged", "updated"]
    assert result["changed"] == 2
    call(ctx, "set_starred", starred=True, message_ids=mids[:1])
    assert ctx.store.data[ctx.store.seed[0]].flags == {r"\Flagged", r"\Seen"}
    call(ctx, "set_read_state", read=False, message_ids=mids)
    assert ctx.store.data[ctx.store.seed[0]].flags == {r"\Flagged"}
    result = call(ctx, "set_starred", starred=False, message_ids=mids)
    assert result["changed"] == 1
    assert all(not m.flags for m in ctx.store.data.values())
    assert len(ctx.ui.approvals) == 4


def test_bulk_flags_use_one_command_per_folder_in_original_result_order(tmp_path):
    ctx = context(tmp_path)
    sent = [ctx.store.add("Sent", sample(i)) for i in (12, 13)]
    first, second, last = ctx.store.seed
    selected = [ctx.refs.issue(r) for r in (first, sent[0], second, sent[1], last)]
    groups = []

    def apply_batch(expected, flag, value):
        assert len(ctx.ui.approvals) == 1
        groups.append([row.ref for row in expected])
        return FlagBatch(
            {row.ref: ctx.store.set_flags(row.ref, {flag: value}).flags for row in expected},
            frozenset(),
        )

    ctx.store.set_flags_many = apply_batch
    preview = call(ctx, "set_read_state", message_ids=selected, read=True, preview_only=True)
    assert preview["count"] == 5 and not groups
    result = call(ctx, "set_read_state", message_ids=selected, read=True)
    assert groups == [[first, last], sent]
    assert [item["message_id"] for item in result["items"]] == selected
    assert result["changed"] == 4 and result["items"][2]["status"] == "unchanged"
    assert not result["partial"]


@pytest.mark.parametrize("missing", ["vanished", "ignored", "deleted", "conflict", "error"])
def test_unverified_bulk_targets_are_unknown_and_interrupt_later_folders(tmp_path, missing):
    ctx = context(tmp_path)
    sent = ctx.store.add("Sent", sample(4))
    first, second, last = ctx.store.seed

    def apply_batch(expected, flag, value):
        assert [row.ref for row in expected] == [first, second, last]
        if missing == "error":
            raise MailError("outcome_unknown", "synthetic disconnect")
        observed = {first: frozenset({flag})}
        skipped = {second}
        if missing == "ignored":
            observed[last] = frozenset()
        elif missing == "deleted":
            observed[last] = frozenset({flag, r"\Deleted"})
        elif missing == "conflict":
            observed[last] = frozenset({flag})
            skipped.add(last)
        return FlagBatch(observed, frozenset(skipped))

    ctx.store.set_flags_many = apply_batch
    result = call(ctx, "set_starred", message_ids=[*ids(ctx), ctx.refs.issue(sent)], starred=True)
    assert result["partial"] and result["items"][-1]["code"] == "interrupted"
    assert result["items"][2]["code"] == "outcome_unknown"
    if missing == "error":
        assert all(it["status"] == "unknown" for it in result["items"][:-1])
    else:
        assert result["changed"] == 1
        assert result["items"][1]["code"] == "changed_since_preview"
    assert not ctx.store.writes


def test_approval_denial_cannot_be_replayed_against_later_call(tmp_path):
    ctx = context(tmp_path)
    selected = ids(ctx)
    ctx.ui.allowed = False
    with pytest.raises(MailError) as error:
        call(ctx, "trash_emails", message_ids=selected)
    assert error.value.code == "cancelled"
    assert not ctx.store.writes
    ctx.ui.allowed = True
    call(ctx, "trash_emails", message_ids=selected[:1])
    assert len(ctx.ui.approvals) == 2
    assert len(ctx.store.writes) == 1 and ctx.store.writes[0][1] == ctx.store.seed[0]


def test_matching_search_freezes_ids_before_confirmation(tmp_path):
    ctx = context(tmp_path)
    first, second, third = ctx.store.seed
    new = []

    def arrival():
        assert not ctx.store.writes
        new.append(ctx.store.add("INBOX", sample(4)))

    ctx.ui.on_approve = arrival
    result = call(ctx, "archive_emails", filters={"unread": True, "subject": "账单"})
    assert result["changed"] == result["matched"] == 2
    assert {operation[1] for operation in ctx.store.writes} == {first, third}
    assert new[0] in ctx.store.data and second in ctx.store.data
    assert {x["message_id"] for x in result["items"]} == {
        row["message_id"] for row in ctx.ui.approvals[0][1]["目标邮件"]
    }


def test_empty_or_over_limit_search_never_mutates_a_partial_set(tmp_path):
    ctx = context(tmp_path)
    result = call(ctx, "set_read_state", read=True, filters={"subject": "不存在的主题"})
    assert result["status"] == "no_matches" and result["matched"] == 0
    for _ in range(98):
        ctx.store.add("INBOX", ctx.store.data[ctx.store.seed[-1]].raw)
    with pytest.raises(MailError) as error:
        call(ctx, "trash_emails", filters={"subject": "账单"})
    assert error.value.code == "incomplete_selection"
    assert not ctx.ui.approvals and not ctx.store.writes


def test_partial_folder_search_cannot_be_approved_as_a_complete_selection(tmp_path, monkeypatch):
    ctx = context(tmp_path)
    original = ctx.store.search

    def fail_sent(folder, criteria):
        if folder == "Sent":
            raise MailError("folder_unavailable", "synthetic unavailable mailbox")
        return original(folder, criteria)

    monkeypatch.setattr(ctx.store, "search", fail_sent)
    with pytest.raises(MailError) as error:
        call(ctx, "move_to_junk", filters={"folders": ["INBOX", "Sent"]})
    assert error.value.code == "incomplete_selection"
    assert not ctx.ui.approvals and not ctx.store.writes


def test_changed_profile_aborts_approved_batch_and_ids_are_session_bound(tmp_path):
    ctx = context(tmp_path)
    active = [ctx.profile]
    ctx.ui.on_approve = lambda: active.append(Profile(address="other@qq.com"))
    ctx._check_profile = lambda: active[-1]
    selected = ids(ctx)
    with pytest.raises(MailError) as error:
        call(ctx, "archive_emails", message_ids=selected)
    assert error.value.code == "profile_changed"
    assert len(ctx.ui.approvals) == 1 and not ctx.store.writes
    other = context(tmp_path)
    with pytest.raises(MailError) as error:
        call(other, "trash_emails", message_ids=selected)
    assert error.value.code == "stale_reference"
    assert not other.ui.approvals and not other.store.writes


@pytest.mark.parametrize("reason", ["profile_changed", "not_configured", "invalid_config"])
def test_configuration_change_after_first_write_interrupts_the_rest(tmp_path, reason):
    ctx = context(tmp_path)

    def current_profile():
        if not ctx.store.writes:
            return ctx.profile
        if reason == "profile_changed":
            return Profile(address="other@qq.com")
        raise MailError(reason, "synthetic configuration error")

    ctx._check_profile = current_profile
    result = call(ctx, "set_starred", message_ids=ids(ctx), starred=True)
    assert result["partial"] and result["changed"] == 1
    assert result["items"][0]["status"] == "updated"
    assert result["items"][1]["code"] == reason
    assert result["items"][2]["code"] == "interrupted"
    assert ctx.store.writes == [("flags", ctx.store.seed[0])]


def test_changed_role_after_local_confirmation_does_not_redirect_messages(tmp_path):
    ctx = context(tmp_path)
    ctx.ui.on_approve = lambda: ctx.store.roles.update({"Archive": None, "项目": "archive"})
    with pytest.raises(MailError) as error:
        call(ctx, "archive_emails", message_ids=ids(ctx))
    assert error.value.code == "folder_changed"
    assert not ctx.store.writes


def test_move_unavailable_does_not_disable_flag_edits(tmp_path):
    ctx = context(tmp_path)
    ctx.store.can_move = False
    with pytest.raises(MailError) as error:
        call(ctx, "archive_emails", message_ids=ids(ctx))
    assert error.value.code == "unsupported"
    assert not ctx.ui.approvals
    assert call(ctx, "set_starred", message_ids=ids(ctx), starred=True)["changed"] == 3


def test_invalid_uid_before_preview_cancels_entire_batch(tmp_path):
    ctx = context(tmp_path)
    selected = ids(ctx)
    ctx.store.data.pop(ctx.store.seed[-1])
    with pytest.raises(MailError) as error:
        call(ctx, "set_read_state", message_ids=selected, read=True)
    assert error.value.code == "stale_reference"
    assert not ctx.ui.approvals and not ctx.store.writes


@pytest.mark.parametrize("mutation", ["vanished", "flag", "header", "size", "deleted"])
def test_refetch_skips_changed_items_while_ignoring_transient_recent(tmp_path, mutation):
    ctx = context(tmp_path)
    first, second, third = ctx.store.seed
    data = ctx.store.data

    def edit():
        data[first] = replace(data[first], flags=frozenset({r"\Recent"}))
        if mutation == "vanished":
            del data[second]
        elif mutation in {"flag", "deleted"}:
            flag = r"\Deleted" if mutation == "deleted" else r"\Answered"
            data[second] = replace(data[second], flags=data[second].flags | {flag})
        elif mutation == "header":
            data[second] = replace(data[second], raw=data[second].raw.replace(b"notice@", b"mailer@"))
        else:
            data[second] = replace(data[second], size=data[second].size + 1)

    ctx.ui.on_approve = edit
    result = call(ctx, "set_starred", message_ids=ids(ctx), starred=True)
    assert result["status"] == "partial" and result["changed"] == 2
    assert result["items"][1]["code"] == "changed_since_preview"
    assert ctx.store.writes == [("flags", first), ("flags", third)]


def test_unverified_flag_response_stops_remaining_batch(tmp_path, monkeypatch):
    ctx = context(tmp_path)
    attempted = []

    def ignored_store(ref, changes):
        attempted.append(ref)
        return ctx.store.data[ref]

    monkeypatch.setattr(ctx.store, "set_flags", ignored_store)
    result = call(ctx, "set_starred", message_ids=ids(ctx), starred=True)
    assert attempted == ctx.store.seed[:1]
    assert result["changed"] == 0 and result["partial"] is True
    assert [r["code"] for r in result["items"]] == ["outcome_unknown", "interrupted", "interrupted"]


@pytest.mark.parametrize("kind", ["flag", "move"])
def test_mismatched_backend_reference_is_not_success(tmp_path, monkeypatch, kind):
    ctx = context(tmp_path)
    selected = ids(ctx)
    wrong = ctx.store.seed[1]
    if kind == "flag":
        mismatched = replace(ctx.store.data[wrong], flags=frozenset({r"\Flagged"}))
        monkeypatch.setattr(ctx.store, "set_flags", lambda ref, changes: mismatched)
        result = call(ctx, "set_starred", message_ids=selected, starred=True)
    else:
        monkeypatch.setattr(ctx.store, "move", lambda ref, destination: wrong)
        result = call(ctx, "archive_emails", message_ids=selected)
    assert result["changed"] == 0 and result["partial"]
    assert [r["code"] for r in result["items"]] == ["outcome_unknown", "interrupted", "interrupted"]
    assert "new_message_id" not in result["items"][0]


def test_unknown_write_stops_batch_without_rolling_back_success(tmp_path):
    ctx = context(tmp_path)
    ctx.store.fail_uid = ctx.store.seed[1].uid
    result = call(ctx, "set_starred", message_ids=ids(ctx), starred=True)
    assert result["partial"] and result["changed"] == 1
    assert [r["status"] for r in result["items"]] == ["updated", "unknown", "skipped"]
    assert ctx.store.writes == [("flags", ctx.store.seed[0])]


def test_known_per_item_rejection_keeps_valid_ids_and_continues(tmp_path, monkeypatch):
    ctx = context(tmp_path)
    selected = ids(ctx)
    original = ctx.store.move

    def refuse_second(ref, destination):
        if ref == ctx.store.seed[1]:
            raise MailError("imap_rejected", "synthetic internal information")
        return original(ref, destination)

    monkeypatch.setattr(ctx.store, "move", refuse_second)
    result = call(ctx, "archive_emails", message_ids=selected)
    assert result["status"] == "partial" and result["changed"] == 2
    assert [r["status"] for r in result["items"]] == ["updated", "failed", "updated"]
    assert result["items"][1]["code"] == "imap_rejected"
    assert ctx.refs.resolve(selected[1]) == ctx.store.seed[1]
    assert "synthetic internal information" not in str(result)
