"""Offline integration of explicit local paths, user consent, MIME and mailbox writes."""

import os
from email import policy
from email.parser import BytesParser

import pytest

from qqmail.contracts import Attachment
from qqmail.files import MAX_ATTACHMENT_BYTES
from qqmail.mime import compose, parse_message
from qqmail.server import Runtime

from .fakes import ACCOUNT, context

DIRECTORY = "synthetic-private-parent"
CONTENT = b"synthetic-attachment-only\x00\xff"
TO = "reader@example.org"
BLIND = "blind@example.org"
WRITES = ("send_email", "create_draft", "update_draft", "send_draft", "forward_emails")


@pytest.fixture
def local(tmp_path):
    path = tmp_path / DIRECTORY / "结算 明细.bin"
    path.parent.mkdir()
    path.write_bytes(CONTENT)
    return path


@pytest.fixture
def mailbox(tmp_path, monkeypatch):
    ctx = context(tmp_path)
    monkeypatch.setattr(ctx.ui, "choose", lambda: pytest.fail("unexpected file picker"))
    return ctx


@pytest.fixture
def reads(mailbox, monkeypatch):
    """The first content read must follow both human approval and profile revalidation."""
    from qqmail.local_paths import LocalPath

    approved = checked = False
    calls = []
    approve = mailbox.ui.approve
    check = mailbox.check_current
    read = LocalPath.read

    def approve_once(*args, **kwargs):
        nonlocal approved
        result = approve(*args, **kwargs)
        approved = True
        return result

    def verify():
        nonlocal checked
        check()
        checked = approved

    def guarded(self, remaining):
        if not checked:
            pytest.fail("file read before confirmation and account check")
        calls.append(remaining)
        return read(self, remaining)

    monkeypatch.setattr(mailbox.ui, "approve", approve_once)
    monkeypatch.setattr(mailbox, "check_current", verify)
    monkeypatch.setattr(LocalPath, "read", guarded)
    return calls


def invoke(ctx, action, *, error=None, **args):
    result = Runtime(lambda: ctx).invoke(action, args)
    # Check both the human-readable fallback and the structured MCP result.
    serialized = result.model_dump_json()
    assert DIRECTORY not in serialized and "synthetic-attachment-only" not in serialized
    if error is not None:
        assert result.isError and result.structuredContent["error"]["code"] == error
        return None
    assert not result.isError, result.structuredContent.get("error")
    return result.structuredContent["data"]


def draft(ctx):
    raw = compose(
        sender=ACCOUNT,
        fields={"to": [TO], "bcc": [BLIND], "subject": "合成样本", "text": "草稿原文"},
        attachments=[Attachment("原附件.txt", "text/plain", b"existing")],
    )
    ref = ctx.store.add("Drafts", raw, [r"\Draft", r"\Seen"])
    return ctx.refs.issue(ref)


def arguments(ctx, action, local):
    args = {"attachments": [{"local_path": str(local)}]}
    if action in {"send_draft", "update_draft"}:
        args["draft_id"] = draft(ctx)
    else:
        args.update(to=[TO], bcc=[BLIND], subject="合成样本", text="本次说明")
    if action == "forward_emails":
        args["message_ids"] = [ctx.refs.issue(ref) for ref in ctx.store.seed[:2]]
    return args


def row(path, data=CONTENT, source="本次授权读取"):
    return {"名称": path.name, "字节": len(data), "完整路径": str(path), "来源": source}


def parse(raw):
    assert DIRECTORY.encode() not in raw
    message = BytesParser(policy=policy.default).parsebytes(raw)
    assert DIRECTORY not in str(message.items())
    assert DIRECTORY not in parse_message(raw)["text"]
    return message


def files(message):
    return [(a.get_filename(), a.get_payload(decode=True)) for a in message.iter_attachments()]


@pytest.mark.parametrize("action", WRITES)
def test_one_approval_reads_once_and_preserves_mime(mailbox, local, reads, action):
    ctx = mailbox
    args = arguments(ctx, action, local)
    old = ctx.draft(args["draft_id"]) if "draft_id" in args else None
    result = invoke(ctx, action, **args)
    assert len(reads) == 1 and len(ctx.ui.approvals) == 1
    assert ctx.ui.offers == [None]
    command, preview = ctx.ui.approvals[0]
    assert command == action and preview["本机附件"] == [row(local)]
    assert "synthetic-attachment-only" not in str(preview)
    body = "草稿原文" if old else "本次说明"
    for item in preview["待发邮件"] if action == "forward_emails" else [preview]:
        assert TO in item["收件人"] and BLIND in item["密送"]
        assert body in item["纯文本"] and "合成样本" in item["主题"]
        if action not in {"create_draft", "update_draft"}:
            assert item["实际投递地址（含密送）"] == [TO, BLIND]

    expected = [("原附件.txt", b"existing")] if old else []
    expected.append((local.name, CONTENT))
    if action in {"create_draft", "update_draft"}:
        assert result["status"] == "saved" and not ctx.sender.mails
        saved = parse(ctx.draft(result["draft_id"]).raw)
        assert saved["Bcc"] == BLIND and files(saved) == expected
        assert body in saved.get_body().get_content()
        return

    if action == "forward_emails":
        assert [item["status"] for item in result["items"]] == ["submitted", "submitted"]
        assert len(ctx.sender.mails) == 2
    else:
        assert result["status"] == "submitted" and len(ctx.sender.mails) == 1
    for index, (sender, recipients, raw) in enumerate(ctx.sender.mails):
        assert sender == ACCOUNT and recipients == [TO, BLIND]
        sent = parse(raw)
        assert "Bcc" not in sent and body in sent.get_body().get_content()
        if action == "forward_emails":
            original, extra = list(sent.iter_attachments())
            assert original.get_content_type() == "message/rfc822"
            assert original.get_payload(0)["Message-ID"] == f"<sample-{index + 1}@example.org>"
            assert (extra.get_filename(), extra.get_payload(decode=True)) == expected[0]
        else:
            assert files(sent) == expected
    if action == "send_draft":
        # The extra file belongs only to the submission, never to an intermediate stored draft.
        assert result["draft"]["state"] == "moved_to_trash"
        assert [w[0] for w in ctx.store.writes] == ["move"]
        retired = ctx.refs.resolve(result["draft"]["message_id"])
        assert ctx.store.data[retired].raw == old.raw


def test_reply_mixes_path_picker_snapshot_and_mail_part(mailbox, local):
    ctx = mailbox
    selected = local.with_name("之前选择.txt")
    selected.write_bytes(b"snapshot")
    handle = ctx.files.add([selected])[0]["file_id"]
    selected.write_bytes(b"new unapproved bytes")
    mid = ctx.refs.issue(ctx.store.seed[0])
    part = parse_message(ctx.store.data[ctx.store.seed[0]].raw)["attachments"][0]
    data = invoke(
        ctx,
        "send_email",
        reply_message_id=mid,
        reply_all=True,
        text="已收到",
        attachments=[
            {"local_path": str(local)},
            {"file_id": handle},
            {"message_id": mid, "attachment_id": part["attachment_id"]},
        ],
    )
    assert data["status"] == "submitted"
    assert len(ctx.ui.approvals) == 1 and len(ctx.sender.mails) == 1
    preview = ctx.ui.approvals[0][1]
    assert preview["本机附件"] == [row(local), row(selected, b"snapshot", "已选择的文件快照")]
    sender, recipients, raw = ctx.sender.mails[0]
    assert sender == ACCOUNT
    assert (
        preview["实际投递地址（含密送）"] == recipients == ["reply@example.org", "review@example.org"]
    )
    sent = parse(raw)
    assert sent["In-Reply-To"] == "<sample-1@example.org>"
    assert sent.get_body().get_content().startswith("已收到")
    assert files(sent) == [
        (local.name, CONTENT),
        (selected.name, b"snapshot"),
        ("明细.txt", b"synthetic file"),
    ]


@pytest.mark.parametrize("action", WRITES)
@pytest.mark.parametrize("reason", ["cancelled", "read_only", "profile_changed"])
def test_denied_access_never_reads_or_writes(mailbox, local, reads, action, reason):
    ctx = mailbox
    args = arguments(ctx, action, local)
    initial = ctx.store.data.copy()
    if reason == "cancelled":
        ctx.ui.allowed = False
    elif reason == "read_only":
        ctx.profile = ctx.profile.model_copy(update={"read_only": True})
    else:
        active = [ctx.profile]
        ctx._check_profile = lambda: active[-1]
        ctx.ui.on_approve = lambda: active.append(ctx.profile.model_copy(update={"read_only": True}))
    invoke(ctx, action, error=reason, **args)
    assert len(ctx.ui.approvals) == (0 if reason == "read_only" else 1)
    assert not reads and not ctx.sender.mails and not ctx.store.writes
    assert ctx.store.data == initial


@pytest.mark.parametrize("action", WRITES)
@pytest.mark.parametrize("replace", [False, True])
def test_changed_local_file_cancels_entire_operation(mailbox, local, action, replace):
    ctx = mailbox
    args = arguments(ctx, action, local)
    initial = ctx.store.data.copy()

    def change():
        if not replace:
            local.write_bytes(b"changed")
            return
        # An entirely different file may have the same byte length and timestamp.
        before = local.stat()
        other = local.with_name("replacement.bin")
        other.write_bytes(b"x" * len(CONTENT))
        os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))
        other.replace(local)

    ctx.ui.on_approve = change
    invoke(ctx, action, error="file_changed", **args)
    assert len(ctx.ui.approvals) == 1
    assert not ctx.sender.mails and not ctx.store.writes and ctx.store.data == initial


def test_same_name_in_two_directories_requires_both_paths_in_single_preview(mailbox, local, reads):
    second = local.parent / "其他" / local.name
    second.parent.mkdir()
    second.write_bytes(b"distinct")
    args = arguments(mailbox, "send_email", local)
    args["attachments"].append({"local_path": str(second)})
    invoke(mailbox, "send_email", **args)
    assert len(mailbox.ui.approvals) == 1 and len(reads) == 2
    assert mailbox.ui.approvals[0][1]["本机附件"] == [row(local), row(second, b"distinct")]
    assert files(parse(mailbox.sender.mails[0][2])) == [
        (local.name, CONTENT),
        (second.name, b"distinct"),
    ]


def test_partial_submission_leaves_original_draft_unmodified(mailbox, local, reads):
    args = arguments(mailbox, "send_draft", local)
    old = mailbox.draft(args["draft_id"])
    mailbox.sender.rejected[BLIND] = 550
    result = invoke(mailbox, "send_draft", **args)
    assert result["status"] == "partially_submitted" and len(reads) == 1
    assert result["draft"]["state"] == "not_removed"
    assert files(parse(mailbox.sender.mails[0][2]))[-1] == (local.name, CONTENT)
    assert mailbox.draft(args["draft_id"]) == old and not mailbox.store.writes


def test_replacing_draft_attachments_uses_only_new_file(mailbox, local, reads):
    args = arguments(mailbox, "update_draft", local)
    result = invoke(mailbox, "update_draft", **args, keep_attachments=False)
    assert result["status"] == "saved" and len(reads) == len(mailbox.ui.approvals) == 1
    assert files(parse(mailbox.draft(result["draft_id"]).raw)) == [(local.name, CONTENT)]


@pytest.mark.parametrize(
    "second",
    [
        {"local_path": "relative.txt"},
        {"local_path": "https://example.invalid/file.pdf"},
        {"local_path": "sandbox:/cloud/item.pdf"},
        {"file_id": "f_" + "x" * 24, "local_path": "another.txt"},
        {"local_path": "file:///private.txt", "approved": True},
        {"bytes": "invalid"},
    ],
)
def test_reject_ambiguous_inputs_before_reading(mailbox, local, reads, second):
    args = arguments(mailbox, "send_email", local)
    args["attachments"].append(second)
    invoke(mailbox, "send_email", error="invalid_input", **args)
    assert not reads and not mailbox.ui.approvals and not mailbox.sender.mails


@pytest.mark.parametrize("scenario", ["repeat", "missing", "large", "sensitive", "count"])
def test_multi_file_validation_is_all_or_nothing(mailbox, local, reads, scenario):
    args = arguments(mailbox, "send_email", local)
    other = local.with_name("second.bin")
    if scenario == "repeat":
        other, error = local, "duplicate_attachment"
    elif scenario == "large":
        with other.open("wb") as output:
            output.truncate(MAX_ATTACHMENT_BYTES)
        error = "attachment_limit"
    elif scenario == "sensitive":
        other = local.with_name(".env")
        other.write_bytes(b"only synthetic content")
        error = "unsafe_file"
    elif scenario == "count":
        args["attachments"] *= 20
        error = "invalid_input"
    else:
        error = "file_unavailable"
    args["attachments"].append({"local_path": str(other)})
    invoke(mailbox, "send_email", error=error, **args)
    assert not mailbox.sender.mails and not mailbox.store.writes
    assert not reads and not mailbox.ui.approvals


def test_forward_batch_one_file_changes_no_partial_delivery(mailbox, local, reads):
    other = local.with_name("second.bin")
    other.write_bytes(b"synthetic second")
    args = arguments(mailbox, "forward_emails", local)
    args["attachments"].append({"local_path": str(other)})
    mailbox.ui.on_approve = other.unlink
    invoke(mailbox, "forward_emails", error="file_changed", **args)
    assert len(mailbox.ui.approvals) == 1
    assert not mailbox.sender.mails and not mailbox.store.writes


def test_approval_applies_to_one_action_only(mailbox, local, reads):
    args = arguments(mailbox, "send_email", local)
    first = invoke(mailbox, "send_email", **args)
    assert first["status"] == "submitted"
    mailbox.ui.allowed = False
    args["to"] = ["another@example.org"]
    invoke(mailbox, "send_email", error="cancelled", **args)
    assert len(mailbox.ui.approvals) == 2
    assert len(reads) == len(mailbox.sender.mails) == 1
    assert not mailbox.grants.path.exists()


def test_auto_attach_eml_scrubs_nested_bcc(mailbox, local):
    path = local.with_suffix(".eml")
    path.write_bytes(
        b"From: sender@example.org\r\nBcc: hidden@example.org\r\nSubject: sample\r\n\r\nbody"
    )
    invoke(mailbox, "send_email", **arguments(mailbox, "send_email", path))
    raw = mailbox.sender.mails[0][2]
    assert b"hidden@example.org" not in raw
    embedded = next(parse(raw).iter_attachments()).get_payload(0)
    assert embedded["Subject"] == "sample" and embedded["Bcc"] is None


def test_host_export_already_available_attach_without_staging(mailbox, tmp_path, reads):
    # A trusted host has exported a cloud report directly to a private temp folder.
    folder = tmp_path / "cloud-export"
    folder.mkdir()
    pdf = folder / "交付报告.pdf"
    data = b"%PDF-1.7\nsynthetic only"
    pdf.write_bytes(data)
    invoke(mailbox, "send_email", **arguments(mailbox, "send_email", pdf))
    assert len(reads) == len(mailbox.ui.approvals) == 1
    assert list(folder.iterdir()) == [pdf] and pdf.read_bytes() == data
    sent = next(parse(mailbox.sender.mails[0][2]).iter_attachments())
    assert sent.get_filename() == pdf.name and sent.get_payload(decode=True) == data
    assert sent.get_content_type() == "application/pdf"
    assert b"cloud-export" not in mailbox.sender.mails[0][2]
