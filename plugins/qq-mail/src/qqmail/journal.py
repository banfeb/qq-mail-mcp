"""Cross-process suppression of duplicate SMTP submissions, including uncertain outcomes."""

from __future__ import annotations

import hashlib
import hmac
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .contracts import MailError


class Journal:
    """Only a keyed digest, timestamp and status are written. Never persist message data."""

    def __init__(self, directory: Path):
        self.directory = directory

    @contextmanager
    def _db(self):
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.directory / "submissions.db", timeout=4)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS secret (id INTEGER PRIMARY KEY, value BLOB)")
                db.execute("INSERT OR IGNORE INTO secret VALUES (1, randomblob(32))")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS sends "
                    "(id BLOB PRIMARY KEY, created INTEGER, status TEXT, draft INTEGER)"
                )
                yield db
        except (sqlite3.Error, OSError):
            raise MailError(
                "journal_unavailable", "无法访问本地防重复发送记录。请检查数据目录。"
            ) from None

    def reserve(self, fingerprint: bytes, *, draft: bool) -> bytes:
        now = int(time.time())
        with self._db() as db:
            salt = db.execute("SELECT value FROM secret WHERE id=1").fetchone()[0]
            key = hmac.digest(salt, fingerprint, hashlib.sha256)
            db.execute(
                "DELETE FROM sends WHERE status='submitted' AND draft=0 AND created < ?", (now - 300,)
            )
            db.execute("DELETE FROM sends WHERE created < ?", (now - 30 * 86400,))
            row = db.execute("SELECT status FROM sends WHERE id=?", (key,)).fetchone()
            if row:
                if row[0] == "submitted":
                    raise MailError(
                        "already_submitted", "此邮件已经提交，请先核实已发送邮件，勿重复投递。"
                    )
                raise MailError(
                    "outcome_unknown", "先前投递仍在处理或结果未知。请人工核实，勿自动重发。"
                )
            db.execute("INSERT INTO sends VALUES (?,?,?,?)", (key, now, "pending", int(draft)))
        return key

    def finish(self, key: bytes, *, submitted: bool) -> None:
        with self._db() as db:
            if submitted:
                db.execute("UPDATE sends SET status='submitted' WHERE id=?", (key,))
            else:
                db.execute("DELETE FROM sends WHERE id=?", (key,))
