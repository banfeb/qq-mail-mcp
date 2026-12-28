"""Ports shared by the protocol adapters and the mail workflows."""

from __future__ import annotations

import secrets
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable


class MailError(Exception):
    """Only sanitized, user-actionable information may cross this boundary."""

    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable

    def public(self) -> dict:
        return {"code": self.code, "message": self.message, "retryable": self.retryable}


@dataclass(frozen=True)
class Ref:
    folder: str
    uidvalidity: int
    uid: int


class Refs:
    """Account/session-scoped opaque handles; no headers or raw bytes retained."""

    def __init__(self, limit: int = 50_000):
        self.limit = limit
        self._ids: OrderedDict[str, Ref] = OrderedDict()
        self._refs: dict[Ref, str] = {}

    def issue(self, ref: Ref) -> str:
        if ref in self._refs:
            key = self._refs[ref]
            self._ids.move_to_end(key)
            return key
        key = "m_" + secrets.token_urlsafe(18)
        self._ids[key] = ref
        self._refs[ref] = key
        if len(self._ids) > self.limit:
            _, old = self._ids.popitem(last=False)
            self._refs.pop(old)
        return key

    def resolve(self, message_id: str) -> Ref:
        if message_id not in self._ids:
            raise MailError("stale_reference", "邮件引用无效或已过期，请重新查询。")
        self._ids.move_to_end(message_id)
        return self._ids[message_id]

    def forget(self, ref: Ref) -> None:
        key = self._refs.pop(ref, None)
        if key is not None:
            self._ids.pop(key, None)


@dataclass(frozen=True)
class Folder:
    name: str
    role: str | None = None
    total: int | None = None
    unread: int | None = None
    selectable: bool = True


@dataclass(frozen=True)
class Fetched:
    ref: Ref
    flags: frozenset[str]
    internaldate: datetime
    size: int
    raw: bytes = field(repr=False)


@dataclass(frozen=True)
class Attachment:
    name: str
    content_type: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class FlagBatch:
    """Unreported targets are uncertain. Only explicitly skipped UIDs escaped the write."""

    observed: dict[Ref, frozenset[str]]
    skipped: frozenset[Ref]


@runtime_checkable
class BulkFlags(Protocol):
    def set_flags_many(self, expected: list[Fetched], flag: str, value: bool) -> FlagBatch: ...


class Store(Protocol):
    def capabilities(self) -> dict: ...
    def folders(self, counts: bool = True) -> list[Folder]: ...
    def create_folder(self, name: str) -> None: ...
    def search(self, folder: str, criteria: list) -> list[Ref]: ...
    def fetch(
        self, refs: list[Ref], *, headers_only: bool = False, max_bytes: int = 33_554_432
    ) -> list[Fetched]: ...
    def set_flags(self, ref: Ref, changes: dict[str, bool]) -> Fetched: ...
    def move(self, ref: Ref, destination: str) -> Ref: ...
    def append(self, folder: str, raw: bytes, flags: list[str]) -> Ref: ...


@dataclass(frozen=True)
class Delivery:
    accepted: list[str]
    rejected: dict[str, int]


class Sender(Protocol):
    def probe(self) -> dict: ...
    def submit(self, sender: str, recipients: list[str], raw: bytes) -> Delivery: ...
