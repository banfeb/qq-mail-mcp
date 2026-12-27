"""Account-scoped grants. Only a local human decision may change this store."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .contracts import MailError
from .settings import mailbox, safe_name

_FLAGS = {"set_read_state", "set_starred"}
_MOVES = {"move_emails", "archive_emails", "trash_emails", "move_to_junk"}
_DAYS = (0, 30, 90, 365)
_SCHEMA = (
    "CREATE TABLE accounts (account BLOB PRIMARY KEY, revision INTEGER NOT NULL, "
    "grants TEXT NOT NULL) WITHOUT ROWID"
)


@dataclass(frozen=True)
class Scope:
    action: str
    destination: str | None = None

    def __post_init__(self) -> None:
        target = self.destination
        if type(self.action) is str:
            if self.action in _FLAGS and target is None:
                return
            if self.action in _MOVES and type(target) is str and target not in {"*", "%"}:
                safe_name(target)
                return
        raise ValueError("此操作或目标不支持长期授权。")


def _safe_path(path: Path, *, directory: bool) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    matches = (
        stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    )
    if not matches or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Invalid permissions path")
    return True


def _expiry(start: int, days: int) -> int | None:
    return start + days * 86400 if days else None


class GrantStore:
    """A single versioned grant list per account, replaced in one SQLite transaction."""

    def __init__(self, directory: Path, address: str, *, clock: Callable[[], float] = time.time):
        self.path = directory.absolute() / "permissions.db"
        self._account = hashlib.sha256(mailbox(address).encode()).digest()
        self._clock = clock

    @contextmanager
    def _transaction(self, *, write: bool):
        try:
            if write:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            exists = _safe_path(self.path.parent, directory=True) and _safe_path(
                self.path, directory=False
            )
            if not write and not exists:
                yield None
                return
            if not exists:
                # Restrict a newly created database even inside a pre-existing directory.
                try:
                    fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    _safe_path(self.path, directory=False)
                else:
                    os.close(fd)
            mode = "rw" if write else "ro"
            uri = self.path.as_uri() + "?mode=" + mode
            with closing(sqlite3.connect(uri, uri=True, timeout=4)) as db, db:
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 * 1024 * 1024)
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                schema = db.execute("SELECT sql FROM sqlite_master").fetchall()
                if write and not schema and version == 0 and self.path.stat().st_size == 0:
                    db.execute(_SCHEMA)
                    db.execute("PRAGMA user_version=1")
                elif version != 1 or schema != [(_SCHEMA,)]:
                    raise ValueError("Unexpected grant schema")
                yield db
        except (sqlite3.Error, OSError, TypeError, ValueError, OverflowError, RecursionError):
            raise MailError(
                "permissions_unavailable", "无法安全读取或更新本机授权。请检查权限设置。"
            ) from None

    def _read(self, db: sqlite3.Connection, now: int) -> tuple[int, dict[Scope, tuple[int, int]]]:
        row = db.execute(
            "SELECT revision, grants FROM accounts WHERE account=?", (self._account,)
        ).fetchone()
        if row is None:
            return 0, {}
        revision, raw = row
        if type(revision) is not int or revision < 1 or not isinstance(raw, str):
            raise ValueError("Invalid grant record")
        records = json.loads(raw)
        if not isinstance(records, list):
            raise TypeError("Invalid grant list")
        active = {}
        seen = set()
        for record in records:
            if not isinstance(record, list) or len(record) != 4:
                raise ValueError("Invalid grant")
            action, target, start, days = record
            scope = Scope(action, target)
            if (
                scope in seen
                or type(start) is not int
                or not 0 <= start <= now
                or type(days) is not int
                or days not in _DAYS
            ):
                raise ValueError("Invalid grant")
            seen.add(scope)
            expiry = _expiry(start, days)
            if expiry is None or now < expiry:
                active[scope] = start, days
        return revision, active

    def snapshot(self) -> tuple[int, dict[Scope, int | None]]:
        """Read fresh on every check, including changes made in another process."""
        with self._transaction(write=False) as db:
            if db is None:
                return 0, {}
            revision, active = self._read(db, int(self._clock()))
            return revision, {scope: _expiry(*term) for scope, term in active.items()}

    def _replace(
        self, db: sqlite3.Connection, revision: int, active: dict[Scope, tuple[int, int]]
    ) -> int:
        rows = [[s.action, s.destination, start, days] for s, (start, days) in active.items()]
        db.execute(
            "INSERT OR REPLACE INTO accounts (account,revision,grants) VALUES (?,?,?)",
            (self._account, revision + 1, json.dumps(rows)),
        )
        return revision + 1

    def change(self, revision: int, *, grant: list[Scope], revoke: list[Scope], days: int) -> int:
        if (
            type(revision) is not int
            or revision < 0
            or type(days) is not int
            or days not in _DAYS
            or not isinstance(grant, list)
            or not isinstance(revoke, list)
            or any(type(s) is not Scope for s in grant + revoke)
            or len(set(grant + revoke)) != len(grant) + len(revoke)
        ):
            raise ValueError("请检查授权范围和有效期。")
        with self._transaction(write=True) as db:
            now = int(self._clock())
            current, active = self._read(db, now)
            if current != revision:
                raise MailError("permissions_changed", "本机授权已变更，请刷新后重试。")
            for scope in revoke:
                active.pop(scope, None)
            for scope in grant:
                active.setdefault(scope, (now, days))
            return self._replace(db, current, active)

    def clear(self) -> None:
        # Preserve a new revision even for an empty account. An older confirmation
        # window must not be able to restore permissions after logout or revocation.
        with self._transaction(write=True) as db:
            revision, _ = self._read(db, int(self._clock()))
            self._replace(db, revision, {})
