"""Bounded MIME parsing. No remote resources, active HTML or attachment paths."""

from __future__ import annotations

import base64
import codecs
import quopri
import re
from dataclasses import dataclass
from email import policy
from email.errors import InvalidBase64LengthDefect, MessageError
from email.header import decode_header
from email.message import EmailMessage
from email.parser import BytesParser
from html.parser import HTMLParser

import nh3

from .contracts import Attachment, MailError

MAX_BYTES = 32 * 1024 * 1024
MAX_HTML = 2 * 1024 * 1024
MIME_ERRORS = (
    MessageError,
    ValueError,
    TypeError,
    LookupError,
    OverflowError,
    AttributeError,
    RecursionError,
    AssertionError,
)
MAX_PARTS = 512
MAX_DEPTH = 24
_HEADER_END = re.compile(rb"\r\n\r\n|\n\n|\r\r")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069\ud800-\udfff]")
_IDS = re.compile(r"<[^<>\s\x00-\x1f\x7f]{1,998}>")
_BREAKS = {"blockquote", "br", "div", "hr", "li", "p", "pre", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}
_TAGS = _BREAKS | {
    "a",
    "b",
    "code",
    "del",
    "em",
    "i",
    "img",
    "ol",
    "s",
    "small",
    "span",
    "strong",
    "sub",
    "sup",
    "table",
    "tbody",
    "td",
    "th",
    "thead",
    "tfoot",
    "u",
    "ul",
}


class _WirePolicy(policy.EmailPolicy):
    """Enforce one RFC 5322 header per fold even on pre-hardening Python versions."""

    def fold_binary(self, name, value):
        data = super().fold_binary(name, value)
        lines = data.split(b"\r\n")
        if (
            len(lines) < 2
            or lines[-1]
            or any(not line.startswith((b" ", b"\t")) for line in lines[1:-1])
            or any(re.search(rb"[\x00-\x08\x0a-\x1f\x7f]", line) for line in lines)
        ):
            raise MailError("invalid_header", "编码后的邮件头不符合换行规则。")
        return data


WIRE = _WirePolicy(linesep="\r\n", cte_type="7bit")
_SAVE = _WirePolicy(linesep="\r\n")


def _attribute(tag: str, name: str, value: str) -> str | None:
    if tag == "img" and name == "src":
        return value if re.fullmatch(r"cid:[a-zA-Z0-9.+_@=-]+", value) else None
    if name == "href" and not value.lower().startswith(("https://", "http://", "mailto:")):
        return None
    return value


def clean_html(value: str) -> str:
    # Use an HTML5 parser, not regular expressions, for the security boundary.
    return nh3.clean(
        value,
        tags=_TAGS,
        attributes={"a": {"href"}, "img": {"src", "alt"}},
        attribute_filter=_attribute,
        clean_content_tags={
            "script",
            "style",
            "iframe",
            "object",
            "svg",
            "math",
            "template",
            "noscript",
        },
        url_schemes={"http", "https", "mailto", "cid"},
        url_relative="deny",
    )


class _VisibleText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BREAKS:
            self.chunks.append("\n")
        elif tag in {"td", "th"}:
            self.chunks.append("\t")
        elif tag == "img":
            self.chunks.append(dict(attrs).get("alt") or "")

    def handle_endtag(self, tag: str) -> None:
        if tag in _BREAKS:
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        self.chunks.append(data)


def html_to_text(safe_html: str) -> str:
    reader = _VisibleText()
    reader.feed(safe_html)
    reader.close()
    return re.sub(r"\n{3,}", "\n\n", "".join(reader.chunks)).strip()


def _decode(data: bytes, charset: str | None) -> str:
    charset = (charset or "").lower()
    if charset in {"gb2312", "gb_2312-80", "gbk", "x-gbk", "cp936"}:
        charset = "gb18030"
    for codec in (charset, "utf-8-sig", "gb18030"):
        if codec and len(codec) <= 64:
            try:
                # Python-only escapes and domain transforms are not email
                # charsets. They can also generate unpaired surrogates.
                if codecs.lookup(codec).name in {
                    "unicode-escape",
                    "raw-unicode-escape",
                    "idna",
                    "punycode",
                }:
                    continue
                return data.decode(codec)
            except (LookupError, UnicodeError, ValueError):
                pass
    return data.decode("utf-8", errors="replace")


def header(message: EmailMessage, key: str) -> str:
    """Decode even malformed inbound address headers without treating them as destinations."""
    raw = next((v for k, v in message.raw_items() if k.lower() == key.lower()), "")
    unfolded = re.sub(r"[\r\n]+[ \t]*", " ", raw)
    try:
        chunks = decode_header(unfolded)
    except (MessageError, ValueError, LookupError):
        chunks = [(unfolded, None)]
    text = "".join(
        _decode(v, charset)
        if isinstance(v, bytes)
        else _decode(v.encode("utf-8", "surrogateescape"), None)
        for v, charset in chunks
    )
    return _CONTROL.sub("", text.replace("\r", " ").replace("\n", " ")).strip()


def ids(message: EmailMessage, key: str) -> list[str]:
    return _IDS.findall(header(message, key))


def _headers(message: EmailMessage) -> dict:
    result = {
        k.replace("-", "_"): header(message, k)
        for k in ("subject", "from", "to", "cc", "bcc", "reply-to", "date")
    }
    result["header_message_id"] = next(iter(ids(message, "message-id")), "")
    result["in_reply_to"] = " ".join(ids(message, "in-reply-to"))
    result["references"] = ids(message, "references")
    return result


def load(raw: bytes, *, headers_only: bool = False) -> EmailMessage:
    """Enforce a part count during parsing, including nested attached messages."""
    if len(raw) > MAX_BYTES:
        raise MailError("message_too_large", "邮件超过 32 MiB 的处理上限。")
    boundary = _HEADER_END.search(raw)
    if (boundary.start() if boundary else len(raw)) > 512 * 1024:
        raise MailError("mime_limit", "邮件头过大，无法安全解析。")
    if headers_only and boundary:
        raw = raw[: boundary.end()]
    remaining = MAX_PARTS

    def factory(*, policy):
        nonlocal remaining
        remaining -= 1
        if remaining < 0:
            raise MailError("mime_limit", "邮件的 MIME 部件数量过多。")
        return EmailMessage(policy=policy)

    parser_policy = policy.default.clone(message_factory=factory)
    message = BytesParser(policy=parser_policy).parsebytes(raw, headersonly=headers_only)
    # Include nested message/rfc822 trees in this check even though they are
    # exposed as one attachment, never as the parent message's body.
    pending = [(message, 0)]
    while pending:
        part, depth = pending.pop()
        if depth > MAX_DEPTH or any(len(v) > 65_536 for _, v in part.raw_items()):
            raise MailError("mime_limit", "邮件嵌套层数或头字段长度超过上限。")
        pending.extend((p, depth + 1) for p in part.iter_parts())
    return message


def _text(part: EmailMessage) -> str:
    value = _decode(part.get_payload(decode=True) or b"", part.get_content_charset())
    return _CONTROL.sub("", value.replace("\r\n", "\n").replace("\r", "\n"))


def part_data(part: EmailMessage) -> bytes:
    if not part.is_multipart():
        data = part.get_payload(decode=True) or b""
        if any(isinstance(d, InvalidBase64LengthDefect) for d in part.defects):
            # email returns the *encoded* body unchanged for an undecodable
            # length. Never identify that fallback as a successful download.
            raise MailError("invalid_attachment", "附件的 Base64 编码已损坏。")
        return data
    if part.get_content_type() in {"message/rfc822", "message/global"}:
        embedded = part.get_payload(0).as_bytes(policy=_SAVE)
        transfer = str(part.get("Content-Transfer-Encoding", "")).strip().lower()
        if transfer == "base64":
            return base64.b64decode(re.sub(rb"\s", b"", embedded), validate=True)
        if transfer == "quoted-printable":
            return quopri.decodestring(embedded)
        return embedded
    return part.as_bytes(policy=_SAVE)


@dataclass
class FilePart:
    part_id: str
    part: EmailMessage
    name: str
    inline: bool

    def data(self) -> bytes:
        return part_data(self.part)

    def metadata(self) -> dict:
        metadata = {
            "attachment_id": self.part_id,
            "filename": self.name,
            "content_type": self.part.get_content_type(),
            "inline": self.inline,
            "content_id": header(self.part, "Content-ID").strip("<>"),
        }
        try:
            metadata["size_bytes"] = len(self.data())
        except (MailError, *MIME_ERRORS):
            # One malformed attachment need not prevent reading the body.
            metadata.update(size_bytes=None, error="invalid_attachment")
        return metadata


class Parts:
    """Use IMAP-style numeric paths so duplicate attachment names stay distinct."""

    def __init__(self, message: EmailMessage):
        self.files: list[FilePart] = []
        self.plain: list[EmailMessage] = []
        self.rich: list[EmailMessage] = []
        self.tree = self._visit(message, "")

    def _visit(self, part: EmailMessage, path: str, related: bool = False) -> dict:
        kind = part.get_content_type()
        disp = part.get_content_disposition()
        filename = part.get_filename()
        part_id = path or "1"
        node = {"part_id": part_id, "content_type": kind, "disposition": disp}
        explicit = disp == "attachment" or bool(filename)
        if not explicit and part.get_content_maintype() == "multipart" and part.is_multipart():
            children = list(part.iter_parts())
            start = part.get_param("start")
            root = next((i for i, p in enumerate(children) if start and p["Content-ID"] == start), 0)
            node["part_id"] = path
            node["parts"] = [
                self._visit(
                    p,
                    f"{path}.{i + 1}" if path else str(i + 1),
                    related or (kind == "multipart/related" and i != root),
                )
                for i, p in enumerate(children)
            ]
        elif not explicit and not related and kind in {"text/plain", "text/html"}:
            (self.plain if kind == "text/plain" else self.rich).append(part)
        else:
            inline = disp != "attachment" and (
                related
                or (kind.startswith("image/") and (disp == "inline" or bool(part["Content-ID"])))
            )
            suffix = ".eml" if kind == "message/rfc822" else ".bin"
            name = _CONTROL.sub("", filename or "").replace("\r", "").replace("\n", "")
            name = re.split(r"[/\\]", name)[-1].strip(" .") or f"attachment-{part_id}{suffix}"
            self.files.append(FilePart(part_id, part, name, inline))
            node["attachment_id"] = part_id
        return node

    def bodies(self, *, html: bool = True) -> tuple[str, str, bool]:
        plain = "\n".join(_text(p) for p in self.plain)
        rich = "\n".join(_text(p) for p in self.rich) if html or not plain.strip() else ""
        safe = clean_html(rich[:MAX_HTML]) if rich else ""
        if not plain.strip() and safe:
            plain = html_to_text(safe)
        return plain, safe, len(rich) > MAX_HTML


def _clip_html(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    # Never return a cut tag, dangling attribute, or half-open HTML tree.
    for extra in (0, 16, 64, 256, 1024):
        preview = clean_html(value[: max(0, limit - extra)])
        if len(preview) <= limit:
            return preview
    return ""


def parse_message(raw: bytes, *, mode: str = "text", max_chars: int = 16_000, offset: int = 0) -> dict:
    if mode not in {"headers", "text", "html", "full"} or max_chars < 0:
        raise MailError("invalid_argument", "读取模式或正文长度无效。")
    if offset < 0 or (offset and mode != "text"):
        raise MailError("invalid_offset", "续读请使用 text 模式和非负字符偏移。")
    try:
        message = load(raw, headers_only=mode == "headers")
        result = _headers(message)
        if mode == "headers":
            return result
        parts = Parts(message)
        plain, rich, clipped = parts.bodies(html=mode != "text")
        if offset > len(plain):
            raise MailError("invalid_offset", "偏移超过了可读取的正文长度。")
        # Page the decoded text, never an arbitrary fragment of HTML or a
        # sequence of bytes in the middle of a multi-byte character.
        result["text"] = plain[offset : offset + max_chars]
        end = offset + len(result["text"])
        result["offset"] = offset
        result["next_offset"] = end if offset < end < len(plain) else None
        if clipped:
            result["html_source_truncated"] = True
        result["attachments"] = [item.metadata() for item in parts.files]
        if mode in {"html", "full"}:
            result["html"] = _clip_html(rich, max_chars)
            clipped |= len(rich) > max_chars
        if mode == "full":
            result["mime_tree"] = parts.tree
        result["truncated"] = clipped or end < len(plain)
        return result
    except MailError:
        raise
    except MIME_ERRORS:
        # email.parsers may include original header values in diagnostic strings.
        raise MailError("invalid_mime", "邮件格式异常，无法安全解析。") from None


def get_attachment(raw: bytes, attachment_id: str) -> Attachment:
    try:
        for item in Parts(load(raw)).files:
            if item.part_id == attachment_id:
                return Attachment(item.name, item.part.get_content_type(), item.data())
    except MailError:
        raise
    except MIME_ERRORS:
        raise MailError("invalid_mime", "邮件附件无法安全解析。") from None
    raise MailError("attachment_not_found", "未找到此附件，请重新读取邮件并选择部件编号。")
