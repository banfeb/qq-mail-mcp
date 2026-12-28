"""Build immutable MIME snapshots. Keep SMTP and mailbox outcomes independent."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr

from . import inputs
from .attachment_plan import AttachmentPlan
from .context import Context
from .contracts import Attachment, Fetched, MailError, Ref
from .imap_store import matches_append
from .mime import append_approved_files, compose, parse_message, prepare_send


def _identity(ctx: Context, requested: str | None, old: Fetched | None = None) -> str:
    if old and requested is None:
        origin = parse_message(old.raw, mode="headers")["from"]
        if origin:
            requested = parseaddr(origin)[1]
    return ctx.profile.choose_sender(requested)


def _build(
    ctx: Context, arg: inputs.Compose, sender: str, files: AttachmentPlan, old: Fetched | None = None
) -> bytes:
    parent = None
    if arg.reply_message_id:
        parent = ctx.fetch(ctx.refs.resolve(arg.reply_message_id)).raw
    return compose(
        sender=sender,
        fields=arg.fields(),
        parent=parent,
        existing=old.raw if old else None,
        attachments=files.ready,
        keep_attachments=arg.keep_attachments if isinstance(arg, inputs.PatchDraft) else True,
        quote_parent=arg.quote_parent,
        reply_all=arg.reply_all,
        own_addresses=ctx.profile.identities,
    )


def _preview(raw: bytes, *, wire: bytes | None = None, recipients: list[str] | None = None) -> dict:
    fields = parse_message(wire or raw, mode="html", max_chars=1_000_000)
    if fields["truncated"]:
        raise MailError("preview_too_large", "正文太长，无法完整预览。请在原客户端核对。")
    bcc = parse_message(raw, mode="headers")["bcc"] if wire else fields["bcc"]
    result = {
        "发件人": fields["from"],
        "收件人": fields["to"],
        "抄送": fields["cc"],
        "密送": bcc,
    }
    if recipients:
        result["实际投递地址（含密送）"] = recipients
    result["主题"] = fields["subject"]
    if fields["in_reply_to"]:
        result["回复原信"] = fields["in_reply_to"]
    result["附件"] = [
        {"名称": item["filename"], "类型": item["content_type"], "字节": item["size_bytes"]}
        for item in fields["attachments"]
    ]
    result["纯文本"] = fields["text"]
    if fields.get("html"):
        result["HTML 源文（已清洗）"] = fields["html"]
    return result


def _verify_old(ctx: Context, old: Fetched) -> None:
    if ctx.fetch(old.ref).raw != old.raw:
        raise MailError("draft_changed", "草稿与预览不一致，请重新打开。")


def _retire(ctx: Context, old: Fetched) -> dict:
    try:
        ctx.check_current()
        _verify_old(ctx, old)
        destination = ctx.folders().role("trash")
        moved = ctx.store.move(old.ref, destination)
        ctx.refs.forget(old.ref)
        return {"state": "moved_to_trash", "message_id": ctx.refs.issue(moved)}
    except MailError as err:
        return {
            "state": "unknown" if err.code == "outcome_unknown" else "not_removed",
            "code": err.code,
        }
    except Exception:  # noqa: BLE001 - cleanup must not hide a successful save or submission
        return {"state": "unknown"}


def save_draft(ctx: Context, arg: inputs.Compose) -> dict:
    ctx.require_write()
    old = None
    if isinstance(arg, inputs.PatchDraft):
        if not (
            arg.fields()
            or arg.attachments
            or arg.from_address
            or arg.reply_message_id
            or not arg.keep_attachments
        ):
            raise MailError("empty_patch", "未提供要更新的草稿内容。")
        old = ctx.draft(arg.draft_id)
    box = ctx.folders().role("drafts")
    sender = _identity(ctx, arg.from_address, old)
    files = AttachmentPlan.prepare(ctx, arg.attachments)
    raw = _build(ctx, arg, sender, files, old)
    preview = {"保存到": box, **_preview(raw)}
    files.describe(preview)
    if old:
        preview["旧版处理"] = "新版本核验后尝试将旧版移至已删除。若无法安全移动，将保留旧版。"
    extra = files.approve(ctx, "update_draft" if old else "create_draft", preview)
    raw = append_approved_files(raw, extra)
    if box != ctx.folders().role("drafts"):
        raise MailError("folder_changed", "草稿箱映射已改变，未写入。")
    if old:
        _verify_old(ctx, old)
    ctx.check_current()
    new = ctx.store.append(box, raw, [r"\Seen", r"\Draft"])
    result = {"draft_id": ctx.refs.issue(new), "status": "saved", "partial": False}
    # Some providers normalize MIME or add headers. Only retire a previous
    # version if we can prove the new copy survived a full round trip.
    try:
        saved = ctx.fetch(new)
        if not matches_append(raw, saved.raw) or r"\draft" not in {f.lower() for f in saved.flags}:
            result.update(status="saved_unverified", partial=True)
    except MailError:
        result.update(status="saved_unverified", partial=True)
    if old:
        result["old_draft"] = _retire(ctx, old) if not result["partial"] else {"state": "not_removed"}
        if result["old_draft"]["state"] != "moved_to_trash":
            result["partial"] = True
    return result


def _sent_copy(ctx: Context, wire: bytes) -> dict:
    """No automatic second copy. Explicit append mode still checks the original Message-ID."""
    try:
        ctx.check_current()
        folder = ctx.folders().role("sent")
        message_id = parse_message(wire, mode="headers")["header_message_id"]
        if not message_id or not message_id.isascii():
            return {"state": "unknown"}
        matches = ctx.store.search(folder, ["HEADER", "Message-ID", message_id])
        if matches:
            if len(matches) == 1:
                header = ctx.fetch(matches[0], headers_only=True)
                if parse_message(header.raw, mode="headers")["header_message_id"] == message_id:
                    return {"state": "found_by_message_id", "message_id": ctx.refs.issue(matches[0])}
            return {"state": "ambiguous"}
        if ctx.profile.sent_copy == "append":
            ref = ctx.store.append(folder, wire, [r"\Seen"])
            return {"state": "appended", "message_id": ctx.refs.issue(ref)}
        return {"state": "not_observed"}
    except MailError as exc:
        return {"state": "unknown", "code": exc.code}
    except Exception:  # noqa: BLE001 - a copy failure must not trigger re-submission
        return {"state": "unknown"}


def _fingerprint(
    account: str, sender: str, recipients: list[str], raw: bytes, old: Fetched | None
) -> bytes:
    # Ignore the generated date, message ID and multipart boundaries. The bytes
    # returned here are keyed again by Journal before touching storage.
    digest = hashlib.sha256()

    def add(value: bytes) -> None:
        digest.update(len(value).to_bytes(8, "big"))
        digest.update(value)

    add(json.dumps([account, sender, sorted(recipients)]).encode())
    if old is not None:
        add(str(old.ref).encode())
        add(old.raw)
    else:
        message = BytesParser(policy=policy.default).parsebytes(raw)
        for index, part in enumerate(message.walk()):
            names = ("From", "To", "Cc", "Subject", "In-Reply-To", "References")
            if index:
                names += ("Message-ID", "Date")
            info = [
                part.get_content_type(),
                part.get_filename(),
                *(str(part.get(k, "")) for k in names),
            ]
            add(json.dumps(info).encode())
            if not part.is_multipart():
                add(part.get_payload(decode=True) or b"")
    return digest.digest()


@dataclass
class _Prepared:
    sender: str
    wire: bytes = field(repr=False)
    recipients: list[str] = field(repr=False)
    preview: dict = field(repr=False)
    source: Ref | None = None


def _prepare(
    sender: str, raw: bytes, source: Ref | None = None, *, extra: list[Attachment] | None = None
) -> _Prepared:
    wire, recipients = prepare_send(raw, sender=sender, attachments=extra)
    return _Prepared(sender, wire, recipients, _preview(raw, wire=wire, recipients=recipients), source)


def _submit(ctx: Context, prepared: _Prepared, old: Fetched | None = None) -> dict:
    ctx.check_current()
    sender, recipients, wire = prepared.sender, prepared.recipients, prepared.wire
    fingerprint = _fingerprint(ctx.profile.address, sender, recipients, wire, old)
    transport = ctx.sender
    key = ctx.journal.reserve(fingerprint, draft=old is not None)
    try:
        delivery = transport.submit(sender, recipients, wire)
    except MailError as err:
        if err.code != "outcome_unknown":
            ctx.journal.finish(key, submitted=False)
        raise
    except Exception:  # noqa: BLE001 - conservatively retain the journal entry on unknown failure
        raise MailError("outcome_unknown", "SMTP 结果未知，请人工核实，切勿自动重发。") from None

    result = {
        "status": "submitted" if delivery.accepted else "rejected",
        "accepted_count": len(delivery.accepted),
        "rejected": delivery.rejected,
        "partial": bool(delivery.rejected),
        "sent_copy": {"state": "not_applicable"},
    }
    try:
        ctx.journal.finish(key, submitted=bool(delivery.accepted))
    except MailError:
        result.update(partial=True, warnings=["journal_update_failed"])
    if delivery.accepted:
        if delivery.rejected:
            result["status"] = "partially_submitted"
        result["sent_copy"] = _sent_copy(ctx, wire)
        if ctx.profile.sent_copy == "append" and result["sent_copy"]["state"] not in {
            "appended",
            "found_by_message_id",
        }:
            result["partial"] = True
    if old:
        result["draft"] = (
            _retire(ctx, old)
            if delivery.accepted and not delivery.rejected
            else {"state": "not_removed"}
        )
        if result["draft"]["state"] != "moved_to_trash":
            result["partial"] = True
    return result


def _notice(ctx: Context) -> str:
    note = "此操作将真实发信，无法撤销。请检查实际收件地址、附件及正文。"
    if ctx.profile.sent_copy == "append":
        note += "未发现已发送副本时会追加一份，服务商延迟保存时可能产生重复副本。"
    return note


def send(ctx: Context, arg: inputs.Compose | inputs.SendDraft) -> dict:
    ctx.require_write()
    old = ctx.draft(arg.draft_id) if isinstance(arg, inputs.SendDraft) else None
    sender = _identity(ctx, arg.from_address, old)
    files = AttachmentPlan.prepare(ctx, arg.attachments)
    if isinstance(arg, inputs.SendDraft):
        assert old is not None
        prepared = _prepare(sender, old.raw, extra=files.ready)
    else:
        prepared = _prepare(sender, _build(ctx, arg, sender, files))
    files.describe(prepared.preview)
    preview = {"发送说明": _notice(ctx)}
    if old:
        preview["草稿处理"] = "全部收件人获 SMTP 接受后，尝试将该版本移至已删除。"
    if isinstance(arg, inputs.Compose) and arg.reply_message_id:
        preview["回复说明"] = "收件人可能来自邮件的 Reply-To。请核对真实地址。"
    extra = files.approve(ctx, "send_draft" if old else "send_email", {**preview, **prepared.preview})
    prepared.wire = append_approved_files(prepared.wire, extra)
    if old:
        _verify_old(ctx, old)
    return _submit(ctx, prepared, old)


def forward(ctx: Context, arg: inputs.Forward) -> dict:
    ctx.require_write()
    sender = _identity(ctx, arg.from_address)
    files = AttachmentPlan.prepare(ctx, arg.attachments)
    planned: list[_Prepared] = []
    total = 0
    for message_id in dict.fromkeys(arg.message_ids):
        source = ctx.refs.resolve(message_id)
        fetched = ctx.fetch(source)
        raw = compose(sender=sender, fields=arg.fields(), attachments=files.ready, forward=fetched.raw)
        total += len(raw)
        if total > 48 * 1024 * 1024:
            raise MailError("attachment_limit", "转发总量过大，请分批选择。")
        prepared = _prepare(sender, raw, source)
        files.describe(prepared.preview)
        header = parse_message(fetched.raw, mode="text", max_chars=1500)
        prepared.preview["原信（完整转发，含附件）"] = {
            "folder": source.folder,
            "from": header["from"],
            "subject": header["subject"],
            "date": header["date"],
            "message_id": message_id,
            "正文预览": header["text"],
            "预览已截断": header["truncated"],
            "原附件": header["attachments"],
        }
        planned.append(prepared)
    extra = files.approve(
        ctx,
        "forward_emails",
        {
            "发送说明": _notice(ctx),
            "分别转发封数": len(planned),
            "待发邮件": [p.preview for p in planned],
        },
    )
    # All messages use the same approved snapshots. Finish the full batch before
    # opening SMTP so a changed file or oversize message cannot cause partial sends.
    if extra:
        total = 0
        for prepared in planned:
            prepared.wire = append_approved_files(prepared.wire, extra)
            total += len(prepared.wire)
            if total > 48 * 1024 * 1024:
                raise MailError("attachment_limit", "转发总量过大，请分批选择。")
    items = []
    stopped = False
    for prepared in planned:
        assert prepared.source is not None
        item = {"source_message_id": ctx.refs.issue(prepared.source)}
        items.append(item)
        if stopped:
            item["status"] = "skipped"
            continue
        try:
            item.update(_submit(ctx, prepared))
            stopped = item["status"] != "submitted"
        except MailError as exc:
            stopped = True
            item.update(status="unknown" if exc.code == "outcome_unknown" else "failed", code=exc.code)
    return {
        "items": items,
        "partial": any(i.get("partial") or i["status"] != "submitted" for i in items),
    }
