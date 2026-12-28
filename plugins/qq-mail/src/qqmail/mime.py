"""QQ Mail MIME API. Outgoing messages are built from allowlisted envelope fields."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from email import policy
from email.encoders import encode_base64
from email.errors import ObsoleteHeaderDefect
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from html import escape

from ._mime_read import (
    MAX_BYTES,
    MAX_DEPTH,
    MAX_HTML,
    MAX_PARTS,
    MIME_ERRORS,
    WIRE,
    Parts,
    clean_html,
    get_attachment,
    header,
    html_to_text,
    ids,
    load,
    parse_message,
    part_data,
)
from .contracts import Attachment, MailError

__all__ = ["append_approved_files", "compose", "get_attachment", "parse_message", "prepare_send"]

_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")
_LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_\x60{}|~.-]+")
_LABEL = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")
_TYPE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*", re.IGNORECASE)
_PROTECTED = {
    "multipart/signed",
    "multipart/encrypted",
    "application/pkcs7-mime",
    "application/x-pkcs7-mime",
    "application/pkcs7-signature",
    "application/x-pkcs7-signature",
    "application/pgp-signature",
    "application/pgp-encrypted",
}


def _check(value: str) -> str:
    if not isinstance(value, str) or _UNSAFE.search(value):
        raise MailError("invalid_header", "邮件头不允许换行或控制字符。")
    return value


def _address(value: Address) -> Address:
    local = value.username
    try:
        domain = value.domain.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise MailError("invalid_address", "邮件地址域名无效。") from None
    if (
        not _LOCAL.fullmatch(local)
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or len(local) > 64
        or len(local) + len(domain) + 1 > 254
        or not all(_LABEL.fullmatch(label) for label in domain.split("."))
    ):
        raise MailError("invalid_address", "邮件地址无效或需要 SMTPUTF8。")
    return Address(_check(value.display_name), local, domain)


def _addresses(raw: str, *, single: bool) -> list[Address]:
    try:
        parsed = policy.default.header_factory("To", _check(raw))
        # "Dr. Zhang <...>" is common in inbound From/Reply-To. The obsolete
        # display-name syntax is safe when re-serialized as a structured Address.
        bad = any(
            not isinstance(defect, ObsoleteHeaderDefect) or str(defect) != "period in 'phrase'"
            for defect in parsed.defects
        )
        if bad or (single and len(parsed.addresses) != 1):
            raise ValueError
        if single and any(g.display_name is not None for g in parsed.groups):
            raise ValueError
        return [_address(a) for a in parsed.addresses]
    except MailError:
        raise
    except MIME_ERRORS:
        raise MailError("invalid_address", "地址格式有误，请为每位收件人单独填写地址。") from None


def _sender(value: str) -> Address:
    addr = _addresses(value, single=True)[0]
    if addr.display_name or addr.addr_spec.lower() != value.lower():
        raise MailError("invalid_address", "请使用已配置的完整发信地址。")
    return addr


def _from_message(msg: EmailMessage | None, key: str) -> list[Address]:
    if msg is None:
        return []
    values = [v for k, v in msg.raw_items() if k.lower() == key.lower()]
    if len(values) > 1:
        raise MailError("invalid_address", "邮件包含重复的地址头，请显式指定收件人。")
    if not values:
        return []
    unfolded = re.sub(r"(?:\r\n|\r|\n)[ \t]+", " ", values[0]).replace("\t", " ")
    unfolded = unfolded.encode("utf-8", "surrogateescape").decode("utf-8")
    return _addresses(unfolded, single=False)


def _unique(values: list[Address], seen: set[str]) -> list[Address]:
    result = []
    for addr in values:
        key = addr.addr_spec.casefold()
        if key not in seen:
            result.append(addr)
            seen.add(key)
    return result


def _recipients(
    fields: dict,
    old: EmailMessage | None,
    parent: EmailMessage | None,
    own: set[str],
    reply_all: bool,
) -> dict[str, list[Address]]:
    defaults: dict[str, list[Address]] = {}
    if parent is not None:
        if "to" not in fields:
            target = _from_message(parent, "Reply-To") or _from_message(parent, "From")
            defaults["to"] = _unique(target, own) if reply_all else target
        if reply_all and "cc" not in fields:
            copied = _from_message(parent, "To") + _from_message(parent, "Cc")
            defaults["cc"] = _unique(copied, own)
            if not defaults.get("to") and "to" not in fields and defaults["cc"]:
                defaults["to"] = [defaults["cc"].pop(0)]
    result = {}
    seen: set[str] = set()
    for key in ("to", "cc", "bcc"):
        if key in fields:
            if not isinstance(fields[key], list):
                raise MailError("invalid_address", "收件人需要按地址列表传入。")
            values = [_addresses(value, single=True)[0] for value in fields[key]]
        elif key in defaults:
            values = defaults[key]
        else:
            values = _from_message(old, key)
        result[key] = _unique(values, seen)
    return result


def _wire_ids(msg: EmailMessage, key: str) -> list[str]:
    return [i for i in ids(msg, key) if i.isascii() and len(i) <= 998]


def _headers(
    out: EmailMessage,
    sender: Address,
    fields: dict,
    recipients: dict[str, list[Address]],
    *,
    parent: EmailMessage | None,
    forward: EmailMessage | None,
    old: EmailMessage | None,
    sending: bool,
) -> None:
    out["From"] = sender
    for key, label in (("to", "To"), ("cc", "Cc"), ("bcc", "Bcc")):
        if recipients[key] and not (sending and key == "bcc"):
            out[label] = recipients[key]
    subject = fields.get("subject")
    if subject is None:
        source = parent if parent is not None else forward if forward is not None else old
        subject = header(source, "Subject") if source is not None else ""
        if parent is not None and not re.match(r"^(?:re|回复|答复)\s*[:：]", subject, re.IGNORECASE):
            subject = "Re: " + subject
        if forward is not None and not re.match(r"^(?:fwd?|转发)\s*[:：]", subject, re.IGNORECASE):
            subject = "Fwd: " + subject
    out["Subject"] = _check(subject)
    _check(str(out["Subject"]))  # Encoded words can decode into line breaks.
    out["Date"] = format_datetime(datetime.now(UTC))
    original_id = _wire_ids(old, "Message-ID") if old is not None and sending else []
    out["Message-ID"] = original_id[0] if original_id else make_msgid(domain=sender.domain)
    if parent is not None:
        reply = _wire_ids(parent, "Message-ID")[:1]
        chain = _wire_ids(parent, "References")
        fallback = _wire_ids(parent, "In-Reply-To")
        if not chain and len(fallback) == 1:
            chain = fallback
        chain += reply
    elif old is not None:
        reply = _wire_ids(old, "In-Reply-To")
        chain = _wire_ids(old, "References")
    else:
        return
    if reply:
        out["In-Reply-To"] = " ".join(reply)
    if chain:
        out["References"] = " ".join(dict.fromkeys(chain))


def _protect_draft(old: EmailMessage) -> None:
    # Editing the clear text, boundaries or encoding can invalidate a signature.
    parts = [old]
    while parts:
        part = parts.pop()
        if part is not old and (part.is_attachment() or part.get_content_maintype() == "message"):
            continue
        kind = part.get_content_type()
        armored = kind == "text/plain" and (part.get_payload(decode=True) or b"").lstrip().startswith(
            (b"-----BEGIN PGP SIGNED MESSAGE-----", b"-----BEGIN PGP MESSAGE-----")
        )
        if kind in _PROTECTED or armored:
            raise MailError("protected_draft", "签名或加密草稿请用原邮件客户端编辑和发送。")
        parts.extend(part.iter_parts())
    if any(len(old.get_all(k, [])) > 1 for k in ("Subject", "Message-ID", "Content-Type")):
        raise MailError("invalid_mime", "草稿包含重复的关键邮件头，请在原客户端检查。")
    if old.defects:
        raise MailError("invalid_mime", "草稿结构异常，请在原客户端检查。")


def _content(
    out: EmailMessage,
    fields: dict,
    old: Parts | None,
    parent: EmailMessage | None,
    quote_parent: bool,
) -> None:
    if old is not None and not ({"text", "html"} & fields.keys()):
        plain, rich, clipped = old.bodies()
        if clipped:
            raise MailError("message_too_large", "无法无损处理超长 HTML 草稿。")
    else:
        rich = fields.get("html", "")
        if len(rich) > MAX_HTML:
            raise MailError("message_too_large", "HTML 正文超过长度上限。")
        rich = clean_html(rich) if rich else ""
        plain = fields.get("text", html_to_text(rich) if rich else "")
    if parent is not None and quote_parent:
        text, _, clipped = Parts(parent).bodies(html=False)
        if clipped or len(text) > 64_000:
            text = text[:64_000] + "\n[原文已截断]"
        lead = f"{header(parent, 'Date')} {header(parent, 'From')} 写道：".strip()
        plain += "\n\n" + lead + "\n" + "\n".join("> " + line for line in text.splitlines())
        if rich:
            rich += (
                f"<p>{escape(lead)}</p><blockquote>"
                + escape(text).replace("\n", "<br>")
                + "</blockquote>"
            )
    out.set_content(plain, charset="utf-8", cte="base64")
    if rich:
        out.add_alternative(rich, subtype="html", charset="utf-8", cte="base64")


def _strip_private(msg: EmailMessage) -> None:
    pending = [(msg, 0)]
    remaining = MAX_PARTS
    while pending:
        part, depth = pending.pop()
        remaining -= 1
        if depth > MAX_DEPTH or remaining < 0:
            raise MailError("mime_limit", "转发的嵌套邮件超过处理上限。")
        # Some clients label an .eml as opaque binary, or even transfer-encode
        # the entire encapsulated message. Inspect its actual headers too.
        is_mail = part.get_content_type() in {"message/rfc822", "message/global"}
        opaque_eml = not part.is_multipart() and (part.get_filename() or "").lower().endswith(".eml")
        transfer = str(part.get("Content-Transfer-Encoding", "7bit")).strip().lower()
        if opaque_eml or (is_mail and transfer not in {"7bit", "8bit", "binary"}):
            if transfer not in {"7bit", "8bit", "binary", "base64", "quoted-printable"}:
                raise MailError("unsupported", "无法确认嵌套邮件的密送信息已移除，未转发。")
            embedded = load(part_data(part))
            if embedded.defects:
                raise MailError("invalid_mime", "嵌套邮件结构异常，未转发。")
            part.set_type("message/rfc822")
            del part["Content-Transfer-Encoding"]
            part["Content-Transfer-Encoding"] = "7bit"
            part.set_payload([embedded])
        elif not part.is_multipart() and transfer in {"7bit", "8bit", "binary"}:
            # A saved draft or forwarded message may contain an 8-bit or
            # binary attachment. Do not require a particular SMTP extension.
            decoded = part_data(part)
            if transfer != "7bit" or not decoded.isascii() or b"\x00" in decoded:
                del part["Content-Transfer-Encoding"]
                part.set_payload(decoded)
                encode_base64(part)
        pending.extend((p, depth + 1) for p in part.iter_parts())
        for key in list(part.keys()):
            if key.lower().endswith("-bcc") or key.lower() in {
                "bcc",
                "delivered-to",
                "x-original-to",
                "envelope-to",
                "x-envelope-to",
                "received",
            }:
                del part[key]


def _add_file(out: EmailMessage, item: Attachment) -> None:
    name = _check(item.name)
    kind = _check(item.content_type).lower()
    if (
        not name
        or "/" in name
        or "\\" in name
        or not _TYPE.fullmatch(kind)
        or kind.startswith("multipart/")
    ):
        raise MailError("invalid_attachment", "附件的文件名或 MIME 类型无效。")
    if kind in {"message/rfc822", "message/global"} or name.lower().endswith(".eml"):
        embedded = load(item.data)
        _strip_private(embedded)
        out.add_attachment(embedded, filename=name, cte="7bit")
    elif kind.startswith("message/"):
        raise MailError("unsupported", "不支持该类嵌套邮件附件。")
    else:
        main, sub = kind.split("/")
        out.add_attachment(item.data, maintype=main, subtype=sub, filename=name)


def _build(
    *,
    sender: str,
    fields: dict,
    attachments: list[Attachment],
    parent: bytes | None,
    forward: bytes | None,
    existing: bytes | None,
    keep_attachments: bool,
    quote_parent: bool,
    reply_all: bool,
    own_addresses: list[str] | None,
    sending: bool,
) -> tuple[bytes, list[str]]:
    if (parent is not None and forward is not None) or (reply_all and parent is None):
        raise MailError("invalid_argument", "回复和转发上下文不匹配。")
    if fields.keys() - {"to", "cc", "bcc", "subject", "text", "html"}:
        raise MailError("invalid_argument", "只接受收件人、主题、纯文本和 HTML 正文。")
    address = _sender(sender)
    prior = load(existing) if existing is not None else None
    replied = load(parent) if parent is not None else None
    forwarded = load(forward) if forward is not None else None
    if prior is not None:
        _protect_draft(prior)
    old = Parts(prior) if prior is not None else None
    own = {s.casefold() for s in (own_addresses or [])} | {sender.casefold()}
    same_parent = (
        prior is not None
        and replied is not None
        and bool(parent_ids := _wire_ids(replied, "Message-ID"))
        and parent_ids[0] in _wire_ids(prior, "In-Reply-To")
    )
    targets = _recipients(
        fields, prior, None if same_parent and not reply_all else replied, own, reply_all
    )
    envelope = [addr.addr_spec for recipients in targets.values() for addr in recipients]
    if sending and not envelope:
        raise MailError("missing_recipients", "请先填写收件人。")
    out = EmailMessage(policy=WIRE)
    _headers(
        out,
        address,
        fields,
        targets,
        parent=None if same_parent else replied,
        forward=forwarded,
        old=prior,
        sending=sending,
    )
    reusing_body = same_parent and not ({"text", "html"} & fields.keys())
    _content(out, fields, old, replied, quote_parent and not reusing_body)
    retained = old.files if old is not None and keep_attachments else []
    total = (
        sum(len(f.data()) for f in retained)
        + sum(len(f.data) for f in attachments)
        + len(forward or b"")
    )
    if total > 20 * 1024 * 1024:
        raise MailError("attachment_too_large", "附件总量超过 20 MiB。")
    # Retain original MIME metadata for existing inline images, including Content-ID.
    html = out.get_body(preferencelist=("html",))
    for item in retained:
        _strip_private(item.part)
        if item.inline and html is not None:
            if html.get_content_type() == "text/html":
                html.make_related()
            html.attach(item.part)
        else:
            if out.get_content_type() != "multipart/mixed":
                out.make_mixed()
            out.attach(item.part)
    if forwarded is not None:
        _strip_private(forwarded)
        out.add_attachment(forwarded, filename="forwarded.eml", cte="7bit")
    for item in attachments:
        _add_file(out, item)
    payload = out.as_bytes(policy=WIRE)
    if len(payload) > MAX_BYTES:
        raise MailError("message_too_large", "编码后的整封邮件超过 32 MiB。")
    return payload, envelope


def compose(
    *,
    sender: str,
    fields: dict,
    attachments: list[Attachment],
    parent: bytes | None = None,
    forward: bytes | None = None,
    existing: bytes | None = None,
    keep_attachments: bool = True,
    quote_parent: bool = True,
    reply_all: bool = False,
    own_addresses: list[str] | None = None,
) -> bytes:
    """Make a draft snapshot, including Bcc. Omitted fields preserve existing values.

    Text and HTML are a single logical field. Replacing just one representation
    clears or regenerates the other so different clients never see a stale body.
    """
    try:
        return _build(
            sender=sender,
            fields=fields,
            attachments=attachments,
            parent=parent,
            forward=forward,
            existing=existing,
            keep_attachments=keep_attachments,
            quote_parent=quote_parent,
            reply_all=reply_all,
            own_addresses=own_addresses,
            sending=False,
        )[0]
    except MailError:
        raise
    except MIME_ERRORS:
        raise MailError("invalid_mime", "无法安全生成邮件，请检查邮件头、正文和附件。") from None


def append_approved_files(raw: bytes, attachments: list[Attachment]) -> bytes:
    """Append exact bytes to a previously prepared message, preserving its envelope and body."""
    if not attachments:
        return raw
    try:
        message = load(raw)
        existing = sum(len(item.data()) for item in Parts(message).files)
        if existing + sum(len(item.data) for item in attachments) > 20 * 1024 * 1024:
            raise MailError("attachment_too_large", "附件总量超过 20 MiB。")
        for item in attachments:
            _add_file(message, item)
        result = message.as_bytes(policy=WIRE)
        if len(result) > MAX_BYTES:
            raise MailError("message_too_large", "编码后的整封邮件超过 32 MiB。")
        return result
    except MailError:
        raise
    except MIME_ERRORS:
        raise MailError("invalid_mime", "无法安全添加附件，未提交邮件。") from None


def prepare_send(
    raw: bytes, *, sender: str, attachments: list[Attachment] | None = None
) -> tuple[bytes, list[str]]:
    """Extract the SMTP envelope including blind recipients, strip blind headers."""
    try:
        return _build(
            sender=sender,
            fields={},
            attachments=attachments or [],
            parent=None,
            forward=None,
            existing=raw,
            keep_attachments=True,
            quote_parent=False,
            reply_all=False,
            own_addresses=None,
            sending=True,
        )
    except MailError:
        raise
    except MIME_ERRORS:
        raise MailError("invalid_mime", "草稿格式异常，未提交发信。") from None
