from dataclasses import replace
from email import policy
from email.parser import BytesParser

import pytest

from qqmail.contracts import MailError
from qqmail.mime import parse_message
from qqmail.tools import dispatch, validate

from .fakes import ACCOUNT, context, sample


def invoke(ctx, name, **kwargs):
    return dispatch(ctx, name, validate(name, kwargs))


def new_draft(ctx):
    result = invoke(
        ctx,
        "create_draft",
        to=["a@example.org"],
        bcc=["blind@example.org"],
        text="合成草稿",
        subject="本地样本",
    )
    return result["draft_id"]


def test_send_envelope_and_bcc_only_in_gui_and_envelope(tmp_path):
    ctx = context(tmp_path, aliases=["alias@example.net"], sent_copy="append")
    data = invoke(
        ctx,
        "send_email",
        text="合成正文",
        subject="主题",
        to=["收件人 <a@example.org>"],
        cc=["cc@example.org"],
        bcc=["b@example.org"],
        from_address="alias@example.net",
    )
    sender, recipients, raw = ctx.sender.mails[0]
    assert sender == "alias@example.net"
    assert recipients == ["a@example.org", "cc@example.org", "b@example.org"]
    assert b"b@example.org" not in raw
    assert data["accepted_count"] == 3 and data["sent_copy"]["state"] == "appended"
    assert ctx.ui.approvals[0][1]["密送"] == "b@example.org"
    assert ctx.ui.approvals[0][1]["实际投递地址（含密送）"] == recipients
    assert "合成正文" in ctx.ui.approvals[0][1]["纯文本"]
    assert ctx.store.fetch([ctx.refs.resolve(data["sent_copy"]["message_id"])])[0].raw == raw
    assert all(
        data not in (tmp_path / "state" / "submissions.db").read_bytes()
        for data in (b"a@example.org", ACCOUNT.encode(), "合成正文".encode(), b"b@example.org")
    )


def test_reply_context_and_invoice_not_a_permission(tmp_path):
    ctx = context(tmp_path)
    mid = ctx.refs.issue(ctx.store.seed[0])
    msg = invoke(ctx, "read_email", message_id=mid)
    assert "转发" in msg["message"]["text"] and not ctx.sender.mails
    assert not ctx.ui.approvals and not ctx.store.writes
    invoke(ctx, "send_email", text="谢谢", reply_message_id=mid, reply_all=True)
    _, recipients, raw = ctx.sender.mails[0]
    assert recipients == ["reply@example.org", "review@example.org"]
    sent = parse_message(raw)
    assert sent["in_reply_to"] == "<sample-1@example.org>"
    assert sent["references"] == ["<sample-1@example.org>"]
    assert "转发" in sent["text"] and sent["text"].startswith("谢谢")
    assert not sent["attachments"]
    assert "Reply-To" in ctx.ui.approvals[0][1]["回复说明"]


@pytest.mark.parametrize(
    "command", ["create_draft", "update_draft", "send_draft", "send_email", "forward_emails"]
)
def test_no_self_confirmation(tmp_path, command):
    ctx = context(tmp_path)
    args = {"text": "测试", "to": ["to@example.org"]}
    if command == "send_draft":
        args = {"draft_id": new_draft(ctx)}
    elif command == "update_draft":
        args["draft_id"] = new_draft(ctx)
    elif command == "forward_emails":
        args["message_ids"] = [ctx.refs.issue(ctx.store.seed[0])]
    ctx.ui.allowed = False
    writes = list(ctx.store.writes)
    with pytest.raises(MailError) as exc:
        invoke(ctx, command, **args, confirm=True)
    assert exc.value.code == "invalid_input"
    with pytest.raises(MailError) as exc:
        invoke(ctx, command, **args)
    assert exc.value.code == "cancelled"
    assert ctx.store.writes == writes and not ctx.sender.mails


def test_cannot_send_random_inbox_as_draft_and_no_unapproved_alias(tmp_path):
    ctx = context(tmp_path)
    mid = ctx.refs.issue(ctx.store.seed[0])
    with pytest.raises(MailError) as exc:
        invoke(ctx, "send_draft", draft_id=mid)
    assert exc.value.code == "not_a_draft"
    with pytest.raises(MailError) as exc:
        invoke(ctx, "send_email", to=["a@example.org"], from_address="other@example.org")
    assert exc.value.code == "sender_not_allowed"
    assert not ctx.sender.mails and not ctx.ui.approvals


@pytest.mark.parametrize("command", ["update_draft", "send_draft"])
def test_concurrent_change_stops_before_write(tmp_path, command):
    ctx = context(tmp_path)
    draft = new_draft(ctx)
    ref = ctx.refs.resolve(draft)
    before = list(ctx.store.writes)

    def concurrent():
        ctx.store.data[ref] = replace(ctx.store.data[ref], raw=sample(300))

    ctx.ui.on_approve = concurrent
    with pytest.raises(MailError) as exc:
        invoke(ctx, command, draft_id=draft, **({"text": "修改"} if command == "update_draft" else {}))
    assert exc.value.code == "draft_changed"
    assert not ctx.sender.mails and ctx.store.writes == before


def test_failed_append_leaves_old_draft(tmp_path):
    ctx = context(tmp_path)
    draft = new_draft(ctx)
    ref = ctx.refs.resolve(draft)

    def reject(*args):
        raise MailError("imap_rejected", "quota")

    ctx.store.append = reject
    with pytest.raises(MailError) as exc:
        invoke(ctx, "update_draft", draft_id=draft, subject="修改")
    assert exc.value.code == "imap_rejected"
    assert ref in ctx.store.data


def test_rewritten_copy_keeps_both_versions(tmp_path):
    ctx = context(tmp_path)
    draft = new_draft(ctx)
    append = ctx.store.append
    ctx.store.append = lambda box, raw, flags: append(box, raw + b"\r\nunexpected", flags)
    update = invoke(ctx, "update_draft", draft_id=draft, html="<b>更新</b>")
    assert update["status"] == "saved_unverified" and update["partial"]
    assert update["old_draft"]["state"] == "not_removed"
    assert len(invoke(ctx, "list_drafts")["drafts"]) == 2


def test_no_move_keeps_sent_draft_and_blocks_replay(tmp_path):
    ctx = context(tmp_path)
    draft = new_draft(ctx)
    ctx.store.can_move = False
    result = invoke(ctx, "send_draft", draft_id=draft)
    assert result["status"] == "submitted" and result["partial"]
    assert result["draft"]["state"] == "not_removed"
    assert ctx.refs.resolve(draft) in ctx.store.data
    with pytest.raises(MailError) as exc:
        invoke(ctx, "send_draft", draft_id=draft)
    assert exc.value.code == "already_submitted"
    assert len(ctx.sender.mails) == 1


def test_partial_submission_does_not_discard_or_repeat_draft(tmp_path):
    ctx = context(tmp_path)
    draft = new_draft(ctx)
    ctx.sender.rejected = {"blind@example.org": 550}
    data = invoke(ctx, "send_draft", draft_id=draft)
    assert data["accepted_count"] == 1 and data["status"] == "partially_submitted"
    assert data["draft"]["state"] == "not_removed"
    assert ctx.refs.resolve(draft) in ctx.store.data


def test_all_rejected_no_false_submission(tmp_path):
    ctx = context(tmp_path)
    ctx.sender.rejected = {"a@example.org": 550}
    result = invoke(ctx, "send_email", to=["a@example.org"], text="文本")
    assert result["status"] == "rejected" and result["accepted_count"] == 0
    assert result["sent_copy"]["state"] == "not_applicable"
    ctx.sender.rejected = {}
    assert invoke(ctx, "send_email", to=["a@example.org"], text="文本")["accepted_count"] == 1


@pytest.mark.parametrize(
    "unknown", [MailError("outcome_unknown", "timeout"), TimeoutError("disconnect")]
)
def test_unknown_outcome_blocks_across_sessions(tmp_path, unknown):
    ctx = context(tmp_path)
    ctx.sender.error = unknown
    new_message = {"to": ["test@example.org"], "text": "内容", "html": "<b>hello</b>"}
    with pytest.raises(MailError) as exc:
        invoke(ctx, "send_email", **new_message)
    assert exc.value.code == "outcome_unknown"
    second = context(tmp_path)
    with pytest.raises(MailError) as exc:
        invoke(second, "send_email", **new_message)
    assert exc.value.code == "outcome_unknown"
    assert len(ctx.sender.mails) == 1 and not second.sender.mails


def test_automatic_sent_copy_is_not_duplicated(tmp_path):
    ctx = context(tmp_path, sent_copy="append")
    submit = ctx.sender.submit

    def copy(sender, recipients, raw):
        ctx.store.add("Sent", raw)
        return submit(sender, recipients, raw)

    ctx.sender.submit = copy
    result = invoke(ctx, "send_email", to=["a@example.org"], text="合成测试")
    assert result["sent_copy"]["state"] == "found_by_message_id"
    assert not ctx.store.writes


def test_failed_sent_copy_never_causes_retry(tmp_path):
    ctx = context(tmp_path, sent_copy="append")

    def unavailable(*args):
        raise MailError("network_error", "错误")

    ctx.store.append = unavailable
    data = invoke(ctx, "send_email", to=["reader@example.org"], text="发送成功")
    assert data["status"] == "submitted" and data["sent_copy"]["state"] == "unknown"
    with pytest.raises(MailError) as exc:
        invoke(ctx, "send_email", to=["reader@example.org"], text="发送成功")
    assert exc.value.code == "already_submitted"
    assert len(ctx.sender.mails) == 1


def test_forward_keeps_attachments_and_hides_private_headers(tmp_path):
    ctx = context(tmp_path)
    raw = b"Bcc: hidden@example.org\r\n" + sample(42, has_file=True)
    mid = ctx.refs.issue(ctx.store.add("INBOX", raw))
    result = invoke(ctx, "forward_emails", message_ids=[mid, mid], to=["a@example.org"])
    assert len(result["items"]) == 1 and not result["partial"]
    data = ctx.sender.mails[0][2]
    msg = BytesParser(policy=policy.default).parsebytes(data)
    original = next(msg.iter_attachments()).get_payload(0)
    assert "Bcc" not in original
    assert next(original.iter_attachments()).get_payload(decode=True) == b"synthetic file"
    assert "明细.txt" in repr(ctx.ui.approvals)


def test_forward_stop_after_uncertain_delivery(tmp_path):
    ctx = context(tmp_path)
    ctx.sender.error = MailError("outcome_unknown", "断线")
    ids = [ctx.refs.issue(ref) for ref in ctx.store.seed]
    result = invoke(ctx, "forward_emails", message_ids=ids, to=["recipient@example.org"])
    assert [m["status"] for m in result["items"]] == ["unknown", "skipped", "skipped"]
    assert len(ctx.sender.mails) == 1
