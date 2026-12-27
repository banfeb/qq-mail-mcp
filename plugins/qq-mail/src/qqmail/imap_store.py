"""QQ IMAP transport. Only local configuration supplies the login and host.

All message operations use UID plus UIDVALIDITY. We deliberately never use
CLOSE or an unqualified EXPUNGE, including on exceptional exit.
"""

from __future__ import annotations

import logging
import re
import ssl
from contextlib import contextmanager, suppress
from datetime import date, datetime
from typing import Self

from imapclient import IMAPClient
from imapclient import exceptions as imap

from .contracts import Fetched, FlagBatch, Folder, MailError, Ref

_HEADER_LIMIT = 512 * 1024
_ROLES = {
    "\\sent": "sent",
    "\\drafts": "drafts",
    "\\trash": "trash",
    "\\junk": "junk",
    "\\archive": "archive",
}
_FLAGS = {
    f.lower(): f for f in (r"\Seen", r"\Flagged", r"\Draft", r"\Answered", r"\Deleted", r"\Recent")
}
_WRITABLE = {r"\Seen", r"\Flagged", r"\Answered"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_TRACE_HEADER = re.compile(
    rb"(?:received|return-path|delivered-to|authentication-results|dkim-signature|(?:x|arc)-[a-z0-9_-]+):",
    re.IGNORECASE,
)


def _same_headers(original: bytes, stored: bytes, *, appended: bool) -> bool:
    """Allow a provider to insert trace fields on APPEND only.

    Every original field must still be present byte-for-byte, in order.
    Additional routing, address or MIME fields would change draft semantics.
    """
    if stored == original:
        return True
    if not appended or len(stored) <= len(original):
        return False
    fields = iter(re.split(rb"\r?\n(?![ \t])", original))
    expected = next(fields)
    for field in re.split(rb"\r?\n(?![ \t])", stored):
        if field == expected:
            expected = next(fields, None)
        elif not _TRACE_HEADER.match(field):
            return False
    return expected is None


def _crlf(raw: bytes) -> bytes:
    # Mirror imaplib's canonical line endings when given an LF-only message.
    return re.sub(rb"(?<!\r)\n|\r(?!\n)", b"\r\n", raw)


def matches_append(original: bytes, stored: bytes) -> bool:
    """Compare a saved draft to the original, including all MIME body bytes."""
    if original == stored:
        return True
    left, sep, body = _crlf(original).partition(b"\r\n\r\n")
    right, sep2, saved_body = _crlf(stored).partition(b"\r\n\r\n")
    return bool(sep and sep2 and body == saved_body and _same_headers(left, right, appended=True))


def _valid_text(value: str) -> None:
    if not isinstance(value, str) or not value or _CONTROL.search(value):
        raise MailError("invalid_input", "IMAP 参数不能为空或包含控制字符。")


def _number(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 0xFFFFFFFF:
        raise MailError("stale_reference", "无有效的邮件编号或文件夹版本，请重新查询。")
    return value


def _flags(values) -> frozenset[str]:
    words = (v.decode("ascii", errors="replace") if isinstance(v, bytes) else str(v) for v in values)
    return frozenset(_FLAGS.get(word.lower(), word) for word in words)


def _parameters(fields) -> dict[bytes, bytes]:
    """Decode BODYSTRUCTURE's flat parameter pairs, rejecting ambiguous duplicates."""
    if fields is None:
        return {}
    if not isinstance(fields, tuple) or not fields or len(fields) % 2:
        raise ValueError("Incomplete MIME parameters")
    result = {}
    for key, value in zip(fields[::2], fields[1::2], strict=True):
        if not isinstance(key, bytes) or not isinstance(value, bytes) or key.lower() in result:
            raise ValueError("Invalid MIME parameters")
        result[key.lower()] = value
    return result


def _attachment_hint(body) -> bool | None:
    """Mirror Parts._visit for common, fully specified IMAPClient BodyData trees.

    IMAPClient groups multipart children into a list at position zero. Require
    the disposition field (possibly NIL) even though RFC 9051 makes it optional.
    If any part is uncertain the caller falls back to parsing the actual MIME.
    """
    pending = [(body, False, 0)]
    visited, found = 0, False
    while pending:
        part, related, depth = pending.pop()
        visited += 1
        if not isinstance(part, tuple) or len(part) < 4 or depth > 16 or visited > 256:
            return None
        multipart = isinstance(part[0], list)
        kind = b"multipart" if multipart else part[0].lower()
        subtype = part[1].lower()
        if not isinstance(subtype, bytes) or not re.fullmatch(rb"[a-z0-9.+_-]+", subtype):
            return None
        params = _parameters(part[2])
        if multipart:
            if not part[0] or len(part[0]) + visited + len(pending) > 256:
                return None
            # A multipart child has no own CID in BODYSTRUCTURE. A "start"
            # parameter may therefore name a root we cannot identify here.
            if b"start" in params or b"name" in params:
                return None
            disposition = part[3]
        else:
            if kind not in {b"text", b"image", b"application", b"video", b"audio", b"font", b"model"}:
                return None
            # TEXT adds a line count after the size. Both forms include MD5
            # before disposition. Embedded message/rfc822 is left to MIME.
            index = 9 if kind == b"text" else 8
            if (
                len(part) <= index
                or not isinstance(part[5], bytes)
                or any(type(n) is not int or n < 0 for n in part[6 : index - 1])
                or any(
                    x is not None and not isinstance(x, bytes)
                    for x in (part[3], part[4], part[index - 1])
                )
            ):
                return None
            disposition = part[index]
        disp, attrs = None, {}
        if disposition is not None:
            if not isinstance(disposition, tuple) or len(disposition) != 2:
                return None
            disp, attrs = disposition[0].lower(), _parameters(disposition[1])
            if disp not in {b"inline", b"attachment"}:
                return None
        if disp != b"attachment" and any(
            key.startswith((b"name*", b"filename*", b"start*")) for key in (*params, *attrs)
        ):
            return None  # ambiguous RFC 2231 names or multipart roots
        if multipart:
            if disp == b"attachment" or b"filename" in attrs:
                return None
            for index, child in enumerate(part[0]):
                pending.append((child, related or (subtype == b"related" and index != 0), depth + 1))
        elif disp == b"attachment":
            found = True
        elif related or (kind == b"image" and (disp == b"inline" or part[3])):
            continue
        elif kind == b"text" and subtype in {b"plain", b"html"}:
            name = attrs.get(b"filename", params.get(b"name"))
            if name is not None:
                if not name.strip():
                    return None
                found = True
        else:
            found = True
    return found


@contextmanager
def _protocol():
    # imaplib exceptions can contain the full command, folder or message.
    try:
        yield
    except MailError:
        raise
    except imap.LoginError:
        raise MailError(
            "auth_failed", "QQ 邮箱未接受登录，请检查 IMAP 开通状态、授权码和登录频率。"
        ) from None
    except ssl.SSLError:
        raise MailError("tls_error", "无法建立可信的 IMAP 加密连接。") from None
    except imap.IMAPClientReadOnlyError:
        raise MailError("unsupported", "此文件夹为只读。") from None
    except (OSError, EOFError, imap.IMAPClientAbortError):
        raise MailError("network_error", "IMAP 连接失败或中断，请稍后重试。", retryable=True) from None
    except imap.IMAPClientError:
        raise MailError("imap_error", "QQ 邮箱拒绝该操作，请检查文件夹、权限和服务限制。") from None
    except (ValueError, KeyError, TypeError, IndexError, OverflowError):
        raise MailError("imap_protocol_error", "无法解析 IMAP 服务器响应。") from None


@contextmanager
def _write(command):
    """Only report success after verification. Never replay an uncertain write."""
    try:
        result = command()
    except (imap.IMAPClientAbortError, imap.ProtocolError):
        raise MailError("outcome_unknown", "IMAP 写入中断，请重新查询后核实，勿直接重试。") from None
    except imap.IMAPClientError:
        raise MailError("imap_rejected", "服务器拒绝写入，请检查目标文件夹、权限或存储空间。") from None
    except Exception:  # noqa: BLE001 - no automatic retry after crossing the write boundary
        raise MailError("outcome_unknown", "未收到可靠的写入结果，请重新查询后核实。") from None
    try:
        yield result
    except Exception:  # noqa: BLE001 - a failed check cannot turn a write into a safe-to-retry error
        raise MailError(
            "outcome_unknown", "无法核实写入结果，可能已部分完成，请先检查相关文件夹。"
        ) from None


def _check_criteria(criteria: list) -> bool:
    """Return whether the query needs an explicit UTF-8 charset."""
    if not isinstance(criteria, (list, tuple)) or not criteria:
        raise MailError("invalid_input", "仅接受结构化搜索条件。")
    utf8 = False
    for term in criteria:
        if isinstance(term, (list, tuple)):
            utf8 |= _check_criteria(term)
        elif isinstance(term, str):
            _valid_text(term)
            utf8 |= not term.isascii()
        elif not isinstance(term, (int, date)):
            raise MailError("invalid_input", "IMAP 搜索条件格式无效。")
    return utf8


def _uid_mapping(client: IMAPClient, response, source: int | None) -> tuple[int, int] | None:
    """IMAPClient 3.x may drop COPYUID from the direct result of UID MOVE.

    The underlying imaplib stores both tagged and untagged response codes.
    SELECT before each write clears previously received codes. Only accept a
    singleton mapping for this exact source, never a sequence or a UID range.
    """
    code = "COPYUID" if source is not None else "APPENDUID"
    values = client._imap.response(code)[1]
    if isinstance(response, bytes):
        tagged = re.match(rb"^\[" + code.encode() + rb" ([^\]]+)\]", response, re.IGNORECASE)
        if tagged:
            values = [*values, tagged.group(1)]
    mappings = set()
    for item in values:
        if not item:
            continue
        fields = item.split()
        if len(fields) != (3 if source is not None else 2) or not all(v.isdigit() for v in fields):
            raise ValueError("Malformed UID mapping")
        if source is not None and int(fields[1]) != source:
            raise ValueError("Unexpected source UID")
        mappings.add((_number(int(fields[0])), _number(int(fields[-1]))))
    if len(mappings) > 1:
        raise ValueError("Conflicting UID mappings")
    return next(iter(mappings), None)


class ImapStore:
    def __init__(self, address: str, auth_code: str):
        self._address = address
        self._auth_code = auth_code
        self._client: IMAPClient

    def __enter__(self) -> Self:
        _valid_text(self._address)
        _valid_text(self._auth_code)
        # IMAPClient routes wire data through these loggers even at debug=5.
        for name in ("imapclient.imaplib", "imapclient.imapclient", "imapclient.util"):
            logging.getLogger(name).disabled = True
        with _protocol():
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            self._client = IMAPClient(
                "imap.qq.com", port=993, ssl=True, ssl_context=context, use_uid=True, timeout=25
            )
            self._client.normalise_times = False  # preserve INTERNALDATE's UTC offset
            try:
                self._client.login(self._address, self._auth_code)
            except Exception:
                with suppress(Exception):
                    self._client.shutdown()
                raise
        return self

    def __exit__(self, *exc):
        self._client.__exit__(*exc)

    def capabilities(self) -> dict:
        with _protocol():
            extensions = {item.decode("ascii").upper() for item in self._client.capabilities()}
            return {
                "extensions": sorted(extensions),
                "move": bool({"MOVE", "UIDPLUS"} & extensions),
            }

    def folders(self, counts: bool = True) -> list[Folder]:
        with _protocol():
            result = []
            for attrs, _, name in self._client.list_folders():
                flags = {attr.lower() for attr in _flags(attrs)}
                selectable = (
                    bool(name)
                    and not _CONTROL.search(name)
                    and not flags.intersection({r"\noselect", r"\nonexistent"})
                )
                roles = {_ROLES[attr] for attr in flags & _ROLES.keys()}
                role = next(iter(roles)) if len(roles) == 1 else None
                if name.upper() == "INBOX":
                    role = "inbox"
                status = {}
                if counts and selectable:
                    try:
                        status = self._client.folder_status(name, ("MESSAGES", "UNSEEN"))
                    except imap.IMAPClientAbortError:
                        raise
                    except imap.IMAPClientError:
                        pass  # A server may deny STATUS on individual folders.
                result.append(
                    Folder(name, role, status.get(b"MESSAGES"), status.get(b"UNSEEN"), selectable)
                )
            return result

    def create_folder(self, name: str) -> None:
        _valid_text(name)
        with _write(lambda: self._client.create_folder(name)):
            if not any(f.name == name and f.selectable for f in self.folders(counts=False)):
                raise ValueError("Unconfirmed folder")

    def _select(self, folder: str, expected: int | None = None, *, writable: bool = False) -> dict:
        _valid_text(folder)
        info = self._client.select_folder(folder, readonly=not writable)
        validity = _number(info.get(b"UIDVALIDITY"))
        if expected is not None and validity != _number(expected):
            raise MailError("stale_reference", "文件夹版本已改变，请重新查询邮件。")
        return info

    def search(self, folder: str, criteria: list) -> list[Ref]:
        charset = "UTF-8" if _check_criteria(criteria) else None
        with _protocol():
            info = self._select(folder)
            try:
                ids = self._client.search(criteria, charset=charset)
            except imap.IMAPClientAbortError:
                raise
            except (imap.IMAPClientError, UnicodeError):
                raise MailError(
                    "search_unsupported", "服务器不支持此搜索条件，可缩小范围后本地筛选。"
                ) from None
            return [Ref(folder, info[b"UIDVALIDITY"], _number(uid)) for uid in ids]

    def attachment_hints(self, refs: list[Ref]) -> dict[Ref, bool]:
        """Read only MIME structure. Missing keys must be resolved by the MIME parser."""
        if not refs:
            return {}
        first = refs[0]
        if any((r.folder, r.uidvalidity) != (first.folder, first.uidvalidity) for r in refs):
            raise MailError("invalid_input", "附件筛选一次只能查询同一版本的一个文件夹。")
        with _protocol():
            self._select(first.folder, first.uidvalidity)
            by_id = {_number(r.uid): r for r in refs}
            ids = list(by_id)
            result = {}
            for start in range(0, len(ids), 32):
                batch = ids[start : start + 32]
                try:
                    rows = self._client.fetch(batch, ["BODYSTRUCTURE"])
                except imap.IMAPClientAbortError:
                    raise
                except (
                    imap.IMAPClientError,
                    AttributeError,
                    ValueError,
                    TypeError,
                    LookupError,
                    AssertionError,
                    RecursionError,
                ):
                    return result
                for uid in batch:
                    try:
                        hint = _attachment_hint(rows[uid][b"BODYSTRUCTURE"])
                    except (AttributeError, ValueError, TypeError, LookupError):
                        continue
                    if hint is not None:
                        result[by_id[uid]] = hint
            return result

    def fetch(
        self, refs: list[Ref], *, headers_only: bool = False, max_bytes: int = 33_554_432
    ) -> list[Fetched]:
        if not refs:
            return []
        first = refs[0]
        if any((r.folder, r.uidvalidity) != (first.folder, first.uidvalidity) for r in refs):
            raise MailError("invalid_input", "一次 IMAP 读取只能包含同一版本的一个文件夹。")
        with _protocol():
            self._select(first.folder, first.uidvalidity)
            by_id = {_number(r.uid): r for r in refs}
            ids = list(by_id)
            found = {}
            for start in range(0, len(ids), 64):
                batch = ids[start : start + 64]
                if not headers_only:
                    sizes = self._client.fetch(batch, ["RFC822.SIZE"])
                    batch = [uid for uid in batch if uid in sizes]
                    if any(sizes[uid][b"RFC822.SIZE"] > max_bytes for uid in batch):
                        raise MailError("message_too_large", "邮件超过本次读取上限，可读取邮件头。")
                if not batch:
                    continue
                section = f"BODY.PEEK[HEADER]<0.{_HEADER_LIMIT + 1}>" if headers_only else "BODY.PEEK[]"
                fields = ["FLAGS", "INTERNALDATE", "RFC822.SIZE"]
                try:
                    records = self._client.fetch(batch, [*fields, section])
                except imap.IMAPClientAbortError:
                    raise
                except imap.IMAPClientError:
                    if not headers_only:
                        raise
                    # Some servers accept PEEK but reject partial header ranges.
                    records = self._client.fetch(batch, [*fields, "BODY.PEEK[HEADER]"])
                for uid in batch:
                    if uid not in records:
                        continue
                    row = records[uid]
                    raw = (
                        row.get(b"BODY[HEADER]<0>", row.get(b"BODY[HEADER]"))
                        if headers_only
                        else row[b"BODY[]"]
                    )
                    size = row.get(b"RFC822.SIZE")
                    if not isinstance(raw, bytes) or type(size) is not int or size < 0:
                        raise MailError("invalid_message", "邮件数据或大小不可用。")
                    if len(raw) > (_HEADER_LIMIT if headers_only else max_bytes):
                        raise MailError("message_too_large", "邮件数据超过读取限制。")
                    if not headers_only and len(raw) != size:
                        raise MailError("invalid_message", "邮件长度与 IMAP 报告不符，未能完整读取。")
                    timestamp = row.get(b"INTERNALDATE")
                    if not isinstance(timestamp, datetime) or timestamp.utcoffset() is None:
                        raise MailError("invalid_message", "服务器没有返回有效的邮件接收时间。")
                    found[uid] = Fetched(by_id[uid], _flags(row[b"FLAGS"]), timestamp, size, raw)
            return [found[r.uid] for r in refs if r.uid in found]

    def _require_writable(self, ref: Ref, desired: set[str]) -> None:
        _number(ref.uid)
        info = self._select(ref.folder, ref.uidvalidity, writable=True)
        permanent = info.get(b"PERMANENTFLAGS", info.get(b"FLAGS"))
        if permanent is not None and not desired.issubset(_flags(permanent)):
            raise MailError("unsupported", "文件夹不允许持久保存所需标志。")

    def _writable(self, ref: Ref, desired: set[str]) -> frozenset[str]:
        self._require_writable(ref, desired)
        rows = self._client.fetch([ref.uid], ["FLAGS"])
        if ref.uid not in rows or r"\Deleted" in _flags(rows[ref.uid][b"FLAGS"]):
            raise MailError("stale_reference", "目标邮件已移动或被标为删除，请先刷新。")
        return _flags(rows[ref.uid][b"FLAGS"])

    def set_flags_many(self, expected: list[Fetched], flag: str, value: bool) -> FlagBatch:
        """One scoped UID STORE per folder. Recheck flags and verify each UID separately."""
        if (
            not 1 <= len(expected) <= 100
            or flag not in {r"\Seen", r"\Flagged"}
            or type(value) is not bool
        ):
            raise MailError("invalid_input", "请检查目标数量和批量标志。")
        first = expected[0].ref
        ids = [_number(row.ref.uid) for row in expected]
        if len(set(ids)) != len(ids) or any(
            row.ref.folder != first.folder or row.ref.uidvalidity != first.uidvalidity
            for row in expected
        ):
            raise MailError("invalid_input", "批量标记必须使用同一版本文件夹中的不同邮件。")
        with _protocol():
            self._require_writable(first, {flag})
            rows = self._client.fetch(ids, ["FLAGS"])
            skipped = set()
            targets = {}
            for row in expected:
                ref = row.ref
                current = rows.get(ref.uid, {}).get(b"FLAGS")
                if current is None:
                    skipped.add(ref)
                    continue
                flags = _flags(current)
                if (
                    r"\Deleted" in flags
                    or (flags ^ row.flags) - {r"\Recent"}
                    or (flag in flags) == value
                ):
                    skipped.add(ref)
                else:
                    targets[ref.uid] = ref
            if not targets:
                return FlagBatch({}, frozenset(skipped))
            change = self._client.add_flags if value else self._client.remove_flags
            with _write(lambda: change(list(targets), [flag], silent=True)):
                self._select(first.folder, first.uidvalidity)
                saved = self._client.fetch(list(targets), ["FLAGS"])
                observed = {
                    ref: _flags(saved[uid][b"FLAGS"])
                    for uid, ref in targets.items()
                    if uid in saved and b"FLAGS" in saved[uid]
                }
                return FlagBatch(observed, frozenset(skipped))

    def set_flags(self, ref: Ref, changes: dict[str, bool]) -> Fetched:
        if (
            not changes
            or not changes.keys() <= _WRITABLE
            or not all(type(v) is bool for v in changes.values())
        ):
            raise MailError("invalid_input", "仅支持修改已读、星标和已回复标志。")
        with _protocol():
            existing = self._writable(ref, set(changes))
            add = [flag for flag, yes in changes.items() if yes and flag not in existing]
            remove = [flag for flag, yes in changes.items() if not yes and flag in existing]
            actions = [(self._client.add_flags, add), (self._client.remove_flags, remove)]
            actions = [(fn, flags) for fn, flags in actions if flags]
            if not actions:
                current = self.fetch([ref], headers_only=True)
                if not current or any((f in current[0].flags) != yes for f, yes in changes.items()):
                    raise MailError("stale_reference", "邮件已被移动或状态已改变，请先刷新。")
                return current[0]
            first, flags = actions[0]
            with _write(lambda: first([ref.uid], flags, silent=True)):
                for fn, subset in actions[1:]:
                    fn([ref.uid], subset, silent=True)
                updated = self.fetch([ref], headers_only=True)[0]
                if any((flag in updated.flags) != value for flag, value in changes.items()):
                    raise ValueError("Unconfirmed flags")
                return updated

    def _destination(self, folder: str) -> dict:
        info = self._select(folder)
        if b"UIDNEXT" not in info:
            # A UID plus the preflight high-water mark lets us distinguish
            # a newly appended or moved message from any old identical copy.
            existing = self._client.search(["UID", "*"])
            info[b"UIDNEXT"] = max((_number(uid) for uid in existing), default=0) + 1
        _number(info[b"UIDNEXT"])
        return info

    def _verify_target(
        self,
        folder: str,
        before: dict,
        mapping: tuple[int, int] | None,
        header: bytes,
        size: int,
        required_flags: set[str],
        *,
        appended: bool = False,
    ) -> Ref:
        validity = before[b"UIDVALIDITY"]
        lower = before[b"UIDNEXT"]
        if mapping:
            if mapping[0] != validity or mapping[1] < lower:
                raise ValueError("Stale UID mapping")
            refs = [Ref(folder, validity, mapping[1])]
        else:
            # Without UIDPLUS, restrict matching to messages created since
            # the preflight. UID n:* can include n-1 when n is above the max.
            refs = [r for r in self.search(folder, ["UID", f"{lower}:*"]) if r.uid >= lower]
            if len(refs) > 64 or any(r.uidvalidity != validity for r in refs):
                raise ValueError("Unreliable UID window")
        header = header.rstrip(b"\r\n")
        targets = []
        for row in self.fetch(refs, headers_only=True):
            stored = row.raw.rstrip(b"\r\n")
            if (
                row.size - size == len(stored) - len(header)
                and _same_headers(header, stored, appended=appended)
                and required_flags <= row.flags
                and r"\Deleted" not in row.flags
            ):
                targets.append(row.ref)
        if len(targets) != 1:
            raise ValueError("No unique target")
        return targets[0]

    def move(self, ref: Ref, destination: str) -> Ref:
        if ref.folder == destination or ref.folder.upper() == destination.upper() == "INBOX":
            raise MailError("invalid_input", "目标文件夹与来源相同。")
        caps = self.capabilities()
        if not caps["move"]:
            raise MailError("unsupported", "服务器缺少 MOVE 和 UIDPLUS，不能安全移动。")
        native = "MOVE" in caps["extensions"]
        with _protocol():
            original = self.fetch([ref], headers_only=True)
            if not original:
                raise MailError("stale_reference", "源邮件已不存在，请重新查询。")
            target = self._destination(destination)
            self._writable(ref, set() if native else {r"\Deleted"})
            command = self._client.move if native else self._client.copy
            with _write(lambda: command([ref.uid], destination)) as response:
                mapping = _uid_mapping(self._client, response, ref.uid)
                if not native and not mapping:
                    # A server advertising UIDPLUS can omit COPYUID. In this
                    # case the original must remain untouched.
                    raise ValueError("No proof of copy")
                result = self._verify_target(
                    destination, target, mapping, original[0].raw, original[0].size, set()
                )
                if not native:
                    self._writable(ref, {r"\Deleted"})
                    self._client.delete_messages([ref.uid], silent=True)
                    self._client.uid_expunge([ref.uid])
                self._select(ref.folder, ref.uidvalidity)
                if ref.uid in self._client.fetch([ref.uid], ["UID"]):
                    raise ValueError("Source still exists")
                return result

    def append(self, folder: str, raw: bytes, flags: list[str]) -> Ref:
        if not set(flags) <= {r"\Draft", r"\Seen", r"\Flagged", r"\Answered"}:
            raise MailError("invalid_input", "存入邮件时指定了不支持的标志。")
        normalized = _crlf(raw)
        header, sep, _ = normalized.partition(b"\r\n\r\n")
        if not sep or len(header) + len(sep) > _HEADER_LIMIT:
            raise MailError("invalid_input", "待保存邮件的头部无效或过长。")
        with _protocol():
            target = self._destination(folder)
            with _write(lambda: self._client.append(folder, normalized, flags=flags)) as response:
                mapping = _uid_mapping(self._client, response, None)
                return self._verify_target(
                    folder, target, mapping, header, len(normalized), set(flags), appended=True
                )
