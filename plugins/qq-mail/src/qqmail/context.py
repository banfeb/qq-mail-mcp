"""One account per server session. Transport objects are replaceable in tests."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path

from . import settings
from .contracts import Fetched, Folder, MailError, Ref, Refs, Sender, Store
from .files import LocalFiles
from .imap_store import ImapStore
from .interaction import Desktop, Interaction
from .journal import Journal
from .permissions import GrantStore
from .queries import Queries
from .settings import ROLE_NAMES, Profile, download_dir, load_secret, read_profile, state_dir
from .smtp_sender import SmtpSender


class FolderIndex:
    """Only explicit mappings and server special-use attributes authorize system roles."""

    def __init__(self, profile: Profile, listed: list[Folder]):
        self.listed = listed
        self.selectable = {folder.name: folder for folder in listed if folder.selectable}
        self.mappings = {}
        self.issues = {}
        for role in ROLE_NAMES:
            configured = profile.folders.get(role)
            if configured is not None:
                target = self.selectable.get(configured)
                if not target or target.role not in (None, role):
                    self.issues[role] = "conflict_or_missing"
                else:
                    self.mappings[role] = target.name
                continue
            names = [f.name for f in self.selectable.values() if f.role == role]
            if len(names) == 1:
                self.mappings[role] = names[0]
            else:
                self.issues[role] = "ambiguous" if names else "unmapped"

    def as_result(self) -> dict:
        return {
            "folders": [asdict(f) for f in self.listed],
            "roles": self.mappings,
            "unresolved_roles": self.issues,
            "counts_scope": "imap_visible",
        }

    def role(self, name: str) -> str:
        if name not in self.mappings:
            raise MailError(
                "folder_unmapped",
                f"无法确定 {name} 文件夹。请先 list_folders 核对，再在本地运行 qq-mail configure --folder {name}=文件夹名。",
            )
        return self.mappings[name]

    def require(self, name: str) -> str:
        if name not in self.selectable:
            raise MailError("folder_not_found", "目标文件夹不存在或不可选。请先 list_folders。")
        return name


class Context:
    def __init__(
        self,
        profile: Profile,
        *,
        store: Store | None = None,
        sender: Sender | None = None,
        interaction: Interaction | None = None,
        data_dir: Path | None = None,
        downloads: Path | None = None,
        check_profile: Callable[[], Profile] | None = None,
    ):
        self.profile = profile
        self.refs = Refs()
        self.queries = Queries(self.refs, folder_roles=profile.folders)
        self.files = LocalFiles()
        self.journal = Journal(data_dir or state_dir())
        self.grants = GrantStore(data_dir or settings.config_dir(), profile.address)
        self.downloads = downloads or download_dir()
        self.ui = interaction or Desktop()
        self._test_store = store
        self._sender = sender
        self._connection: ImapStore | None = None
        self._last_used = 0.0
        self._check_profile = check_profile

    @classmethod
    def local(cls) -> Context:
        return cls(read_profile(), check_profile=read_profile)

    @property
    def store(self) -> Store:
        if self._test_store is not None:
            return self._test_store
        if time.monotonic() - self._last_used > 150:
            self.close()
        if self._connection is None:
            address = self.profile.address
            store = ImapStore(address, load_secret(address))
            self._connection = store.__enter__()
        self._last_used = time.monotonic()
        return self._connection

    @property
    def sender(self) -> Sender:
        if self._sender is not None:
            return self._sender
        if self._test_store is not None:
            raise MailError("no_sender", "模拟邮箱没有配置发送通道。")
        address = self.profile.address
        return SmtpSender(address, load_secret(address))

    def close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            with suppress(Exception):
                connection.__exit__(None, None, None)

    def folders(self, counts: bool = False) -> FolderIndex:
        return FolderIndex(self.profile, self.store.folders(counts=counts))

    def require_write(self) -> None:
        if self.profile.read_only:
            raise MailError("read_only", "此账户处于只读模式，写入与发送已禁用。")

    def check_current(self) -> None:
        # A cancelled MCP request may leave an in-flight OS confirmation waiting.
        # Check the worker's cancellation state again before any side effect.
        if self._check_profile:
            from anyio.from_thread import check_cancelled

            with suppress(RuntimeError):  # No AnyIO worker when running the CLI synchronously.
                check_cancelled()
        if self._check_profile and self._check_profile() != self.profile:
            raise MailError("profile_changed", "账户配置已更改，请刷新后重试。")

    def approve(self, action: str, preview: dict, *, remember: str | None = None) -> int | None:
        if action != "download_attachment":
            self.require_write()
        if remember is None:
            self.ui.approve(action, self.profile.address, preview)
            self.check_current()
            return None
        choice = self.ui.approve(action, self.profile.address, preview, remember=remember)
        self.check_current()
        return choice

    def fetch(self, ref: Ref, headers_only: bool = False) -> Fetched:
        rows = self.store.fetch([ref], headers_only=headers_only)
        if len(rows) != 1 or rows[0].ref != ref or r"\deleted" in {f.lower() for f in rows[0].flags}:
            raise MailError("stale_reference", "邮件已移动、已删除或引用已过期，请刷新。")
        return rows[0]

    def draft(self, draft_id: str) -> Fetched:
        ref = self.refs.resolve(draft_id)
        if ref.folder != self.folders().role("drafts"):
            raise MailError("not_a_draft", "仅允许操作当前草稿箱内的邮件。")
        return self.fetch(ref)
