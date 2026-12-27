"""Bounded, read-only mailbox queries. No MIME payloads are kept in cursors."""

from __future__ import annotations

import json
import re
import secrets
import time
import unicodedata
from collections import Counter, OrderedDict, defaultdict, deque
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from itertools import islice, zip_longest
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from .contracts import Fetched, MailError, Ref, Refs, Store
from .mime import parse_message

_CHINA = timezone(timedelta(hours=8))
_MAX_FOLDERS = 48
_MAX_CANDIDATES = 50_000
_HEADER_WINDOW = 512
_MAX_BODIES = 128
_MESSAGE_BYTES = 32 * 1024 * 1024
_HEADER_BUDGET = _MESSAGE_BYTES
_BODY_BUDGET = 2 * _MESSAGE_BYTES
_RESPONSE_BYTES = 2 * 1024 * 1024
_THREAD_HEADERS = 1_024
_CURSOR_SECONDS = 600
_CURSOR_COUNT = 16
_SELECTION_HEADERS = 2_048
_SELECTION_BODIES = 256
_SELECTION_SECONDS = 20
_SCOPE_NOTE = "仅覆盖 QQ 当前允许 IMAP 收取的邮件，历史收取范围可能受账户设置限制。"

_Text = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^[^\x00-\x1f\x7f]+$")]
_Date = Annotated[
    str,
    Field(
        pattern=r"^\d{4}-\d\d-\d\d([Tt ]\d\d:\d\d(:\d\d(\.\d{1,6})?)?(Z|[+-]\d\d:?[0-5]\d)?)?$",
        max_length=32,
    ),
]


def _bound(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_CHINA)
        return dt.astimezone(UTC)
    except (ValueError, OverflowError):
        raise ValueError("请使用有效的 ISO 日期或带时区的日期时间。") from None


class SearchFilter(BaseModel):
    """All supplied conditions must match. Text searches are literal and case-insensitive."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    folders: list[_Text] | None = Field(
        default_factory=lambda: ["INBOX"],
        min_length=1,
        max_length=_MAX_FOLDERS,
        description="文件夹名称列表。省略时只查 INBOX，显式 null 查询全部可选文件夹。",
    )
    subject: _Text | None = Field(None, description="解码后的主题包含此文本。")
    sender: _Text | None = Field(None, description="发件人地址或显示名包含此文本。")
    recipient: _Text | None = Field(None, description="收件人或抄送人包含此文本。")
    to: _Text | None = Field(None, description="只匹配 To。")
    cc: _Text | None = Field(None, description="只匹配 Cc。")
    keyword: _Text | None = Field(
        None, description="搜索主题、发件人、收件人、抄送人和正文，不读附件内容。"
    )
    since: _Date | None = Field(None, description="含起点的 ISO 日期或日期时间。未指定时区按 UTC+8。")
    before: _Date | None = Field(
        None, description="不含终点的 ISO 日期或日期时间。未指定时区按 UTC+8。"
    )
    date_field: Literal["received", "sent"] = Field(
        "received", description="收件时间或邮件头的发件时间。"
    )
    unread: StrictBool | None = Field(None, description="true 只查未读，false 只查已读。")
    starred: StrictBool | None = Field(None, description="true 只查星标，false 排除星标。")
    has_attachment: StrictBool | None = Field(None, description="是否有普通 MIME 附件，排除内嵌图片。")

    @field_validator("since", "before", mode="before")
    @classmethod
    def _date_string(cls, value):
        return value.isoformat() if isinstance(value, date) else value

    @model_validator(mode="after")
    def _check_bounds(self):
        start, stop = _bound(self.since), _bound(self.before)
        if start and stop and start >= stop:
            raise ValueError("时间范围的起点须早于终点。")
        values = [self.subject, self.sender, self.recipient, self.to, self.cc, self.keyword]
        if any(not v.strip() for v in (*values, *(self.folders or [])) if v is not None):
            raise ValueError("筛选条件与文件夹名不可为空白。")
        return self


def _criteria(filters: SearchFilter) -> list:
    # IMAP compares calendar dates ignoring time and offset. Use a wider UTC window,
    # then compare exact instants and decoded Unicode strings locally.
    criteria = ["UNDELETED"]
    if filters.unread is not None:
        criteria.append("UNSEEN" if filters.unread else "SEEN")
    if filters.starred is not None:
        criteria.append("FLAGGED" if filters.starred else "UNFLAGGED")
    prefix = "SENT" if filters.date_field == "sent" else ""
    for value, operator, delta in ((filters.since, "SINCE", -1), (filters.before, "BEFORE", 2)):
        instant = _bound(value)
        if instant and 1 < instant.year < 9999:
            criteria.extend([prefix + operator, instant.date() + timedelta(days=delta)])
    return criteria


def _text(s: str) -> str:
    return unicodedata.normalize("NFKC", s).casefold()


def _flags(item: Fetched) -> set[str]:
    return {flag.casefold() for flag in item.flags}


def _visible(item: Fetched) -> bool:
    return r"\deleted" not in _flags(item)


def _metadata(item: Fetched) -> dict:
    flags = _flags(item)
    return {
        "folder": item.ref.folder,
        "received_at": item.internaldate.isoformat(),
        "size_bytes": item.size,
        "unread": r"\seen" not in flags,
        "starred": r"\flagged" in flags,
    }


def _matches_flags(item: Fetched, filters: SearchFilter) -> bool:
    flags = _flags(item)
    return (
        r"\deleted" not in flags
        and (filters.unread is None or filters.unread == (r"\seen" not in flags))
        and (filters.starred is None or filters.starred == (r"\flagged" in flags))
    )


def _summary(item: Fetched, headers: dict) -> dict:
    fields = ("subject", "from", "to", "cc", "date")
    out = {key: headers.get(key, "")[:512] for key in fields}
    out["truncated"] = any(len(headers.get(key, "")) > 512 for key in fields)
    return {**out, **_metadata(item)}


def _sent_date(raw: str) -> datetime | None:
    try:
        dt = parsedate_to_datetime(raw)
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _incomplete(reason: str) -> MailError:
    return MailError(
        "incomplete_selection",
        f"{reason}未执行。请缩小日期、文件夹等范围，或分页后明确指定要处理的邮件 ID。",
    )


@dataclass
class _SelectionBudget:
    """Batch previews may traverse several windows but must never act on a prefix."""

    deadline: float
    header_bytes: int = 0
    bodies: int = 0
    body_bytes: int = 0

    def check(self):
        if time.monotonic() >= self.deadline:
            raise _incomplete("批量筛选超时。")
        if (
            self.header_bytes > _HEADER_BUDGET
            or self.bodies > _SELECTION_BODIES
            or self.body_bytes > _BODY_BUDGET
        ):
            raise _incomplete("批量筛选所需的下载量或正文数量超过限制。")


def _batches(refs: list[Ref], size: int):
    groups: dict[tuple[str, int], list[Ref]] = defaultdict(list)
    for ref in dict.fromkeys(refs):
        groups[ref.folder, ref.uidvalidity].append(ref)
    for group in groups.values():
        for offset in range(0, len(group), size):
            yield group[offset : offset + size]


def _fetch(
    store: Store,
    refs: list[Ref],
    *,
    headers: bool,
    failures: dict[Ref, str],
    budget: _SelectionBudget | None = None,
) -> dict[Ref, Fetched]:
    """Fetch in folder-local UID batches. An omitted UID is not a successful read."""
    pending = deque(_batches(refs, 64 if headers else 12))
    remaining = _HEADER_BUDGET if headers else _BODY_BUDGET
    over_budget = "header_budget_exceeded" if headers else "read_budget_exceeded"
    splits = 8  # Isolate an oversized message without unbounded malformed-batch retries.
    result = {}
    while pending:
        batch = pending.popleft()
        if budget:
            budget.check()
        if remaining <= 0:
            failures.update(dict.fromkeys(batch, over_budget))
            continue
        try:
            rows = store.fetch(batch, headers_only=headers, max_bytes=_MESSAGE_BYTES)
        except MailError as exc:
            if splits and len(batch) > 1 and exc.code in {"message_too_large", "invalid_message"}:
                mid = len(batch) // 2
                pending.extendleft([batch[mid:], batch[:mid]])
                splits -= 1
            else:
                failures.update(dict.fromkeys(batch, exc.code))
            continue
        if budget and headers:
            budget.header_bytes += sum(len(row.raw) for row in rows)
            budget.check()
        found = {row.ref: row for row in rows}
        for ref in batch:
            row = found.get(ref)
            if row is None:
                failures[ref] = "message_not_found"
            elif len(row.raw) > remaining:
                failures[ref] = over_budget
                remaining = 0
            else:
                result[ref] = row
                remaining -= len(row.raw)
    return result


@dataclass(frozen=True)
class _Page:
    """Time-limited UID snapshot. Neither message bodies nor summaries are cached."""

    refs: tuple[Ref, ...]
    folders: tuple[str, ...]
    candidates: int
    signature: tuple[str, bool]
    expires: float
    offset: int = 0
    pending: tuple[Ref, ...] = ()
    matched: int = 0
    skipped: int = 0
    warnings: tuple[str, ...] = ()

    def coverage(self) -> dict:
        return {
            "scope": "imap_visible",
            "history_coverage": "unknown",
            "note": _SCOPE_NOTE,
            "folders": list(self.folders),
            "candidates": self.candidates,
            "scanned": self.offset,
            "skipped": self.skipped,
            "matched": self.matched,
            "scan_complete": self.offset == self.candidates and self.skipped == 0 and not self.warnings,
            "order": "newest_in_scanned_window",
        }


def _folder_candidates(
    store: Store, name: str, filters: SearchFilter, budget: _SelectionBudget | None
) -> list[Ref]:
    if budget:
        budget.check()
    try:
        refs = store.search(name, _criteria(filters))
    except MailError as exc:
        if exc.code != "search_unsupported":
            raise
        if budget:
            budget.check()
        refs = store.search(name, ["ALL"])
    if any(ref.folder != name for ref in refs):
        raise MailError("invalid_response", "服务器返回了与查询范围不符的邮件。")
    return sorted(set(refs), key=lambda r: r.uid, reverse=True)


def _balance(groups: list[list[Ref]], available: int) -> None:
    """Keep small folders intact, then divide remaining memory among busy folders."""
    for i, group in enumerate(sorted(groups, key=len)):
        remaining = len(groups) - i
        del group[(available + remaining - 1) // remaining :]
        available -= len(group)


def _snapshot(
    store: Store,
    filters: SearchFilter,
    *,
    ids_only: bool,
    folders: list[str] | None = None,
    limit: int = _MAX_CANDIDATES,
    budget: _SelectionBudget | None = None,
) -> _Page:
    names = folders if folders is not None else filters.folders
    if names is None:
        names = [folder.name for folder in store.folders(counts=False) if folder.selectable]
    names = list(dict.fromkeys("INBOX" if name.upper() == "INBOX" else name for name in names))
    warnings = set()
    if len(names) > _MAX_FOLDERS:
        warnings.add("folder_limit")
        names = names[:_MAX_FOLDERS]
    if not names:
        raise MailError("folder_unavailable", "当前没有可查询的文件夹。")
    groups = []
    count = 0
    errors = []
    for name in names:
        try:
            refs = _folder_candidates(store, name, filters, budget)
        except MailError as exc:
            if exc.code in {"incomplete_selection", "invalid_response"}:
                raise
            errors.append(exc)
            warnings.add(exc.code)
            continue
        count += len(refs)
        groups.append(refs[:limit])
        if count > limit:
            if budget:
                raise _incomplete(f"批量筛选候选邮件超过 {limit} 封。")
            _balance(groups, limit)
    if not groups:
        raise errors[0]
    # Interleave folders so one busy inbox cannot crowd out all sent messages.
    interleaved = (ref for row in zip_longest(*groups) for ref in row if ref is not None)
    return _Page(
        tuple(islice(interleaved, limit)),
        tuple(names),
        count,
        (filters.model_dump_json(), ids_only),
        time.monotonic() + _CURSOR_SECONDS,
        warnings=tuple(sorted(warnings)),
    )


class _Matcher:
    """Apply filters to decoded headers first. Download MIME only if still needed."""

    def __init__(self, filters: SearchFilter):
        self.filters = filters
        self.start, self.stop = _bound(filters.since), _bound(filters.before)
        fields = {
            "subject": filters.subject,
            "from": filters.sender,
            "to": filters.to,
            "cc": filters.cc,
        }
        self.terms = {k: _text(v) for k, v in fields.items() if v}
        self.recipient = _text(filters.recipient or "")
        self.keyword = _text(filters.keyword or "")

    def header(self, item: Fetched) -> tuple[datetime, dict, bool] | None:
        if not _matches_flags(item, self.filters):
            return None
        fields = parse_message(item.raw, mode="headers")
        stamp = item.internaldate
        if self.filters.date_field == "sent":
            stamp = _sent_date(fields["date"])
            if not stamp:
                raise MailError("invalid_sent_date", "发件时间缺失或无法解析。")
        if (self.start and stamp < self.start) or (self.stop and stamp >= self.stop):
            return None
        if any(value not in _text(fields[k]) for k, value in self.terms.items()):
            return None
        if self.recipient and not any(self.recipient in _text(fields[k]) for k in ("to", "cc")):
            return None
        needs_text = bool(self.keyword) and not any(
            self.keyword in _text(fields[k]) for k in ("subject", "from", "to", "cc")
        )
        return stamp, _summary(item, fields), needs_text

    def candidates(
        self,
        store: Store,
        headers: dict[Ref, Fetched],
        failures: dict[Ref, str],
        budget: _SelectionBudget | None,
    ) -> dict[Ref, tuple[datetime, dict, bool]]:
        """Prune metadata mismatches before requesting optional IMAP BODYSTRUCTURE."""
        matches = {}
        for ref, item in headers.items():
            try:
                if match := self.header(item):
                    matches[ref] = match
            except MailError as exc:
                failures[ref] = exc.code
        wanted = self.filters.has_attachment
        if wanted is not None:
            for ref, attached in _attachment_hints(store, list(matches), budget).items():
                if attached == wanted:
                    _, summary, _ = matches[ref]
                    summary["has_attachment"] = attached
                else:
                    del matches[ref]
        return matches

    def verify_bodies(
        self, rows: dict[Ref, Fetched], pending: dict[Ref, tuple[dict, bool]], failures: dict[Ref, str]
    ) -> dict[Ref, dict]:
        hits = {}
        for ref, item in rows.items():
            summary, needs_text = pending[ref]
            if not _matches_flags(item, self.filters):
                failures[ref] = "flags_changed"
                continue
            try:
                detail = parse_message(item.raw, mode="text", max_chars=_MESSAGE_BYTES)
            except MailError as exc:
                failures[ref] = exc.code
                continue
            attached = any(not part["inline"] for part in detail["attachments"])
            if self.filters.has_attachment is not None and self.filters.has_attachment != attached:
                continue
            if needs_text and self.keyword not in _text(detail["text"]):
                if detail.get("truncated"):
                    failures[ref] = "body_truncated"
                continue
            hits[ref] = {**summary, **_metadata(item), "has_attachment": attached}
        return hits


def _attachment_hints(
    store: Store, refs: list[Ref], budget: _SelectionBudget | None
) -> dict[Ref, bool]:
    """Missing/ambiguous structure is unknown. Only explicit booleans replace MIME inspection."""
    lookup = getattr(store, "attachment_hints", None)
    if not callable(lookup):
        return {}
    result = {}
    for batch in _batches(refs, 32):
        if budget:
            budget.check()
        try:
            hints = lookup(batch)
        except NotImplementedError:
            break
        except MailError as exc:
            if exc.code not in {"unsupported", "search_unsupported"}:
                raise
            continue
        if isinstance(hints, dict):
            for ref in batch:
                if isinstance(hints.get(ref), bool):
                    result[ref] = hints[ref]
    return result


def _scan(
    store: Store,
    filters: SearchFilter,
    page: _Page,
    *,
    budget: _SelectionBudget | None = None,
) -> tuple[_Page, dict[Ref, dict]]:
    """Run one bounded search window. A following page can resume before the next body."""
    failures: dict[Ref, str] = {}
    candidates = page.refs[page.offset : page.offset + _HEADER_WINDOW]
    headers = _fetch(store, list(candidates), headers=True, failures=failures, budget=budget)
    matcher = _Matcher(filters)
    matches = matcher.candidates(store, headers, failures, budget)
    hits: dict[Ref, dict] = {}
    dates: dict[Ref, datetime] = {}
    bodies: dict[Ref, tuple[dict, bool]] = {}
    body_bytes = 0
    consumed = 0

    for index, ref in enumerate(candidates, 1):
        consumed = index
        if failures.get(ref) == "header_budget_exceeded" and index > 1:
            consumed -= 1
            break
        if ref not in matches:
            continue
        item = headers[ref]
        dates[ref], summary, needs_text = matches[ref]
        if not needs_text and (filters.has_attachment is None or "has_attachment" in summary):
            hits[ref] = summary
        elif item.size > min(_MESSAGE_BYTES, _BODY_BUDGET):
            failures[ref] = "message_too_large"
        elif len(bodies) >= _MAX_BODIES or body_bytes + item.size > _BODY_BUDGET:
            consumed -= 1
            break
        else:
            bodies[ref] = (summary, needs_text)
            body_bytes += item.size

    # Do not report failures for metadata that was prefetched but not consumed yet.
    failures = {ref: failures[ref] for ref in candidates[:consumed] if ref in failures}
    if budget:
        budget.bodies += len(bodies)
        budget.body_bytes += body_bytes
        budget.check()
    rows = _fetch(store, list(bodies), headers=False, failures=failures, budget=budget)
    hits.update(matcher.verify_bodies(rows, bodies, failures))
    ordered = sorted(hits, key=lambda r: (dates[r], r.uid, r.folder), reverse=True)
    updated = replace(
        page,
        offset=page.offset + consumed,
        pending=tuple(ordered),
        matched=page.matched + len(ordered),
        skipped=page.skipped + len(failures),
        warnings=tuple(sorted(set(page.warnings).union(failures.values()))),
    )
    return updated, hits


def _resume(
    store: Store, page: _Page, filters: SearchFilter, targets: list[Ref]
) -> tuple[_Page, dict[Ref, dict]]:
    summaries = {}
    # Revalidate snapshot UIDs before handing out a later page.
    failures: dict[Ref, str] = {}
    headers = _fetch(store, targets, headers=True, failures=failures)
    for ref, item in headers.items():
        if not _matches_flags(item, filters):
            failures[ref] = "flags_changed"
            continue
        try:
            summaries[ref] = _summary(item, parse_message(item.raw, mode="headers"))
            if filters.has_attachment is not None:
                summaries[ref]["has_attachment"] = filters.has_attachment
        except MailError as exc:
            failures[ref] = exc.code
    if failures:
        page = replace(
            page,
            skipped=page.skipped + len(failures),
            warnings=tuple(sorted(set(page.warnings).union(failures.values()))),
        )
    return page, summaries


def _load_messages(
    store: Store,
    unique: list[Ref],
    mode: str,
    failures: dict[Ref, str],
    headers: dict[Ref, Fetched] | None,
) -> dict[Ref, Fetched]:
    """Preflight aggregate size for batches, reusing thread headers if available."""
    if mode == "headers":
        items = _fetch(store, unique, headers=True, failures=failures)
    elif len(unique) <= 1:
        items = _fetch(store, unique, headers=False, failures=failures)
    else:
        if headers is None:
            headers = _fetch(store, unique, headers=True, failures=failures)
        wanted, remaining = [], _BODY_BUDGET
        for ref in unique:
            item = headers.get(ref)
            if item is None:
                continue
            if not _visible(item):
                failures[ref] = "pending_deletion"
            elif item.size > _MESSAGE_BYTES:
                failures[ref] = "message_too_large"
            elif item.size > remaining:
                failures[ref] = "read_budget_exceeded"
            else:
                remaining -= item.size
                wanted.append(ref)
        items = _fetch(store, wanted, headers=False, failures=failures)
    return items


class Queries:
    """One instance per authenticated mailbox session."""

    def __init__(self, refs: Refs, *, folder_roles: dict[str, str] | None = None):
        self.refs = refs
        self._roles = {name: role for role, name in (folder_roles or {}).items()}
        self._pages: OrderedDict[str, _Page] = OrderedDict()

    def _page(
        self, store: Store, filters: SearchFilter, ids_only: bool, next_page_token: str | None
    ) -> _Page:
        now = time.monotonic()
        for token in list(self._pages):
            if self._pages[token].expires <= now:
                del self._pages[token]
        if next_page_token is None:
            page = _snapshot(store, filters, ids_only=ids_only)
        else:
            page = self._pages.get(next_page_token)
            if page is None or page.signature != (filters.model_dump_json(), ids_only):
                raise MailError("invalid_cursor", "分页令牌无效、已过期或查询条件已更改，请重新搜索。")
        return page

    def search(
        self,
        store: Store,
        filters: SearchFilter,
        *,
        max_results: int = 20,
        next_page_token: str | None = None,
        ids_only: bool = False,
    ) -> dict:
        if not 1 <= max_results <= 100:
            raise MailError("invalid_argument", "每页可查询 1 到 100 封邮件。")
        page = self._page(store, filters, ids_only, next_page_token)
        summaries: dict[Ref, dict] = {}
        if not page.pending:
            page, summaries = _scan(store, filters, page)
        targets = list(page.pending[:max_results])
        if targets and not summaries:
            page, summaries = _resume(store, page, filters, targets)
        matched = [ref for ref in targets if ref in summaries]
        ids = [self.refs.issue(ref) for ref in matched]
        token = None
        if len(page.pending) > len(targets) or page.offset < len(page.refs):
            token = "p_" + secrets.token_urlsafe(24)
            self._pages[token] = replace(page, pending=page.pending[len(targets) :])
            if len(self._pages) > _CURSOR_COUNT:
                self._pages.popitem(last=False)
        coverage = page.coverage()
        warnings = list(page.warnings)
        if page.offset < len(page.refs):
            warnings.append("scan_continues_on_next_page")
        if len(page.refs) < page.candidates:
            warnings.append("candidate_limit_narrow_search")
        result = {
            "message_ids": ids,
            "next_page_token": token,
            "partial": not coverage["scan_complete"],
            "coverage": coverage,
            "warnings": warnings,
        }
        if not ids_only:
            result["messages"] = [
                {"message_id": key, **summaries[ref]} for ref, key in zip(matched, ids, strict=True)
            ]
        return result

    def matching_ids(self, store: Store, filters: SearchFilter) -> list[str]:
        """Resolve an entire selection for a write preview, or fail without returning any IDs."""
        budget = _SelectionBudget(time.monotonic() + _SELECTION_SECONDS)
        page = _snapshot(store, filters, ids_only=True, limit=_SELECTION_HEADERS, budget=budget)
        budget.check()
        if page.warnings or page.candidates != len(page.refs):
            raise _incomplete("有文件夹无法完整查询。")
        selected = []
        while page.offset < len(page.refs):
            previous = page.offset
            page, _ = _scan(store, filters, page, budget=budget)
            budget.check()
            if page.offset <= previous or page.warnings or page.skipped:
                raise _incomplete("部分邮件无法读取或核实。")
            if page.matched > 100:
                raise _incomplete("批量操作最多允许 100 封。")
            selected.extend(page.pending)
        return [self.refs.issue(ref) for ref in selected]

    def _resolve(self, message_ids: list[str]) -> tuple[list[Ref], list[dict]]:
        if not 1 <= len(message_ids) <= 30:
            raise MailError("invalid_argument", "每次请传入 1 到 30 个邮件 ID。")
        refs, errors = [], []
        for index, key in enumerate(message_ids):
            try:
                refs.append(self.refs.resolve(key))
            except MailError as exc:
                errors.append({"message_id": key, "code": exc.code, "index": index})
        return refs, errors

    def _messages(
        self,
        store: Store,
        refs: list[Ref],
        mode: str,
        max_chars: int,
        headers: dict[Ref, Fetched] | None = None,
        *,
        offset: int = 0,
    ) -> tuple[dict[Ref, dict], dict[Ref, str]]:
        if mode not in {"headers", "text", "html", "full"} or not 1 <= max_chars <= 200_000:
            raise MailError("invalid_argument", "请检查邮件读取模式或正文长度上限。")
        failures: dict[Ref, str] = {}
        unique = list(dict.fromkeys(refs))
        items = _load_messages(store, unique, mode, failures, headers)
        messages = {}
        remaining = _RESPONSE_BYTES
        counts = Counter(refs)
        for ref in unique:
            item = items.get(ref)
            if item is None:
                failures.setdefault(ref, "message_not_found")
                continue
            if not _visible(item):
                failures[ref] = "pending_deletion"
                continue
            try:
                fields = parse_message(item.raw, mode=mode, max_chars=max_chars, offset=offset)
            except MailError as exc:
                failures[ref] = exc.code
                continue
            message = {**fields, **_metadata(item), "message_id": self.refs.issue(ref)}
            size = len(json.dumps(message, ensure_ascii=False).encode("utf-8")) * counts[ref]
            if size > remaining:
                failures[ref] = "response_too_large"
            else:
                remaining -= size
                messages[ref] = message
        return messages, failures

    def read(
        self,
        store: Store,
        message_ids: list[str],
        *,
        mode: str = "text",
        max_chars: int = 16_000,
        offset: int = 0,
    ) -> dict:
        refs, errors = self._resolve(message_ids)
        messages, failures = self._messages(store, refs, mode, max_chars, offset=offset)
        invalid = {entry["index"] for entry in errors}
        resolved = iter(refs)
        ordered = []
        for index, key in enumerate(message_ids):
            if index in invalid:
                continue
            ref = next(resolved)
            if ref in failures:
                errors.append({"message_id": key, "code": failures[ref], "index": index})
            else:
                ordered.append(messages[ref])
        warnings = ["body_truncated"] if any(m.get("truncated") for m in ordered) else []
        return {
            "messages": ordered,
            "errors": sorted(errors, key=lambda e: e["index"]),
            "partial": bool(errors or warnings),
            "warnings": warnings,
        }

    def _thread_candidates(
        self, store: Store, anchors: list[Ref], requested: list[Ref]
    ) -> tuple[list[Ref], list[str], set[str]]:
        # Always include the seed messages, even if they predate the bounded history scan.
        names = [ref.folder for ref in anchors]
        warnings = set()
        try:
            folders = [f for f in store.folders(counts=False) if f.selectable]
            folders.sort(key=lambda f: (f.role or self._roles.get(f.name)) not in {"inbox", "sent"})
            exclude = {"drafts", "junk", "trash"}
            names.extend(
                f.name
                for f in folders
                if f.role not in exclude and self._roles.get(f.name) not in exclude
            )
        except MailError as exc:
            warnings.add(exc.code)
        try:
            page = _snapshot(store, SearchFilter(), ids_only=True, folders=names, limit=_THREAD_HEADERS)
            warnings.update(page.warnings)
            if page.candidates > len(page.refs):
                warnings.add("thread_scan_limit")
            scan = list(dict.fromkeys([*requested, *page.refs]))
            names = list(page.folders)
        except MailError as exc:
            warnings.add(exc.code)
            scan = list(requested)
            names = list(dict.fromkeys(ref.folder for ref in anchors))
        return scan, names, warnings

    def _group_threads(
        self,
        anchors: list[Ref],
        nodes: dict[Ref, _Node],
        items: dict[Ref, Fetched],
        max_messages: int,
        errors: list[dict],
    ) -> tuple[list[tuple[list[Ref], list[Ref], set[str]]], list[Ref]]:
        """Coalesce repeated seeds and reserve space for each conversation's anchor."""
        index = _ThreadIndex(nodes)
        groups, selected = [], []
        covered = set()
        for anchor in anchors:
            if anchor in covered:
                continue
            members, problems = index.connected(anchor)
            covered.update(members)
            seeds = [ref for ref in anchors if ref in members]
            order = sorted(members, key=lambda r: (items[r].internaldate, r.uid, r.folder))
            take = min(max_messages, 100 - len(selected))
            if not take:
                errors.extend(
                    {"message_id": self.refs.issue(r), "code": "read_budget_exceeded"} for r in seeds
                )
                continue
            if len(order) > take:
                problems.add("thread_truncated")
                order = order[-take:]
                if anchor not in order:
                    order[0] = anchor
            groups.append((seeds, order, problems))
            selected.extend(order)
        return groups, selected

    def threads(
        self,
        store: Store,
        message_ids: list[str],
        *,
        max_messages: int = 10,
        max_chars: int = 4_000,
    ) -> dict:
        if not 1 <= max_messages <= 100:
            raise MailError("invalid_argument", "每个会话可读取 1 到 100 封邮件。")
        refs, errors = self._resolve(message_ids)
        requested = list(dict.fromkeys(refs))
        failures: dict[Ref, str] = {}
        items = _fetch(store, requested, headers=True, failures=failures)
        nodes = _nodes(items, failures)
        anchors = [ref for ref in requested if ref in nodes]
        for ref in requested:
            if ref in failures:
                errors.append({"message_id": self.refs.issue(ref), "code": failures[ref]})
        if not anchors:
            return {"threads": [], "errors": errors, "partial": True, "warnings": [], "coverage": {}}
        scan, names, warnings = self._thread_candidates(store, anchors, requested)
        other = _fetch(store, scan[len(requested) :], headers=True, failures=failures)
        nodes.update(_nodes(other, failures))
        items.update(other)
        if "thread_scan_limit" in warnings and "header_budget_exceeded" not in failures.values():
            extra = _related_refs(store, anchors, names, nodes, set(scan))
            additional = _fetch(store, extra, headers=True, failures=failures)
            nodes.update(_nodes(additional, failures))
            scan.extend(extra)
            items.update(additional)
        warnings.update(failures.values())
        groups, selected = self._group_threads(anchors, nodes, items, max_messages, errors)
        bodies, read_failures = self._messages(store, selected, "text", max_chars, items)
        threads = []
        for seeds, order, problems in groups:
            rows = [bodies[ref] for ref in order if ref in bodies]
            for ref in order:
                if ref in read_failures:
                    errors.append({"message_id": self.refs.issue(ref), "code": read_failures[ref]})
                    problems.add(read_failures[ref])
            if any(row.get("truncated") for row in rows):
                problems.add("body_truncated")
            threads.append(
                {
                    "anchor_id": self.refs.issue(seeds[0]),
                    "anchor_ids": [self.refs.issue(r) for r in seeds],
                    "message_ids": [row["message_id"] for row in rows],
                    "messages": rows,
                    "partial": bool(problems or warnings),
                    "warnings": sorted(problems | warnings),
                }
            )
        return {
            "threads": threads,
            "errors": errors,
            "warnings": sorted(warnings),
            "partial": bool(errors or warnings or any(t["partial"] for t in threads)),
            "coverage": {
                "scope": "imap_visible",
                "history_coverage": "unknown",
                "note": _SCOPE_NOTE,
                "method": "reference_headers",
                "folders": names,
                "scanned": len(scan),
                "skipped": len(failures),
                "scan_complete": not warnings,
            },
        }


@dataclass(frozen=True)
class _Node:
    own: str
    parents: tuple[str, ...]
    truncated: bool

    @classmethod
    def from_headers(cls, fields: dict) -> _Node:
        parents = list(dict.fromkeys([*fields["references"], *fields["in_reply_to"].split()]))
        return cls(fields["header_message_id"], tuple(parents[-64:]), len(parents) > 64)


def _nodes(items: dict[Ref, Fetched], failures: dict[Ref, str]) -> dict[Ref, _Node]:
    nodes = {}
    for ref, item in items.items():
        if not _visible(item):
            failures[ref] = "pending_deletion"
            continue
        try:
            nodes[ref] = _Node.from_headers(parse_message(item.raw, mode="headers"))
        except MailError as exc:
            failures[ref] = exc.code
    return nodes


def _related_refs(
    store: Store, anchors: list[Ref], folders: list[str], nodes: dict[Ref, _Node], seen: set[Ref]
) -> list[Ref]:
    """Look up older parents/replies when they may fall outside the recent header sample."""
    known = {node.own for node in nodes.values()}
    queries = []
    for anchor in anchors:
        node = nodes.get(anchor)
        if not node:
            continue
        if node.parents and node.parents[-1] not in known:
            queries.append(("Message-ID", node.parents[-1]))
        queries.extend([("References", node.own), ("In-Reply-To", node.own)])
    # Only pass simple, bounded IDs as IMAP search data. All graph edges are
    # subsequently validated against fetched headers, never inferred from a hit.
    attempts = (
        (folder, field, mid)
        for field, mid in dict.fromkeys(queries)
        if re.fullmatch(r"<[A-Za-z0-9._%+=-]{1,160}@[A-Za-z0-9._-]{1,128}>", mid)
        for folder in folders[:3]
    )
    extra = []
    for folder, field, mid in islice(attempts, 8):
        try:
            matches = store.search(folder, ["UNDELETED", "HEADER", field, mid])
        except MailError:
            # Optional optimization. These results are already marked partial.
            break
        for ref in reversed(matches):
            if ref.folder == folder and ref not in seen:
                extra.append(ref)
                seen.add(ref)
                if len(extra) == 32:
                    return extra
    return extra


class _ThreadIndex:
    """Join via RFC 5322 reference headers only. An ambiguous ID never joins unrelated mail."""

    def __init__(self, nodes: dict[Ref, _Node]):
        self.nodes = nodes
        ids = Counter(node.own for node in nodes.values() if node.own)
        self.ambiguous = {mid for mid, n in ids.items() if n > 1}
        self.owners = {n.own: ref for ref, n in nodes.items() if n.own and n.own not in self.ambiguous}
        self.children = defaultdict(set)
        for ref, node in nodes.items():
            for mid in node.parents:
                if mid not in self.ambiguous:
                    self.children[mid].add(ref)

    def connected(self, start: Ref) -> tuple[set[Ref], set[str]]:
        members, problems, visited = set(), set(), set()
        queue = deque([start])
        while queue:
            ref = queue.popleft()
            if ref in members:
                continue
            members.add(ref)
            node = self.nodes[ref]
            if not node.own:
                problems.add("missing_message_id")
            if node.truncated:
                problems.add("references_truncated")
            for mid in (node.own, *node.parents):
                if not mid or mid in visited:
                    continue
                visited.add(mid)
                if mid in self.ambiguous:
                    problems.add("duplicate_message_id")
                    continue
                if mid in self.owners:
                    queue.append(self.owners[mid])
                else:
                    problems.add("missing_parent")
                queue.extend(self.children[mid])

        if self._has_cycle(members):
            problems.add("reference_cycle")
        return members, problems

    def _has_cycle(self, members: set[Ref]) -> bool:
        # Topological elimination detects directed reference cycles even when the
        # References list names multiple ancestors. Avoid recursion on deep chains.
        degree = {r: sum(mid in self.owners for mid in self.nodes[r].parents) for r in members}
        queue = deque(r for r, n in degree.items() if not n)
        while queue:
            ref = queue.popleft()
            for child in self.children[self.nodes[ref].own]:
                degree[child] -= 1
                if degree[child] == 0:
                    queue.append(child)
        return any(degree.values())
