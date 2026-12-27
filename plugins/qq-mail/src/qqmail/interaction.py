"""Isolated, local, deny-by-default human interaction for stdio clients."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Protocol

from .contracts import MailError


class Interaction(Protocol):
    def approve(
        self, action: str, account: str, preview: dict, *, remember: str | None = None
    ) -> int | None: ...
    def choose(self) -> list[Path]: ...


class Desktop:
    def _request(self, request: dict) -> dict:
        # Only a static program name appears in the process table. The payload
        # goes down a private pipe, never through the shell or command line.
        try:
            proc = subprocess.run(
                [sys.executable, "-I", str(Path(__file__).with_name("_dialog.py"))],
                input=json.dumps(request, ensure_ascii=False).encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=48,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                check=True,
            )
            return json.loads(proc.stdout)
        except subprocess.TimeoutExpired:
            raise MailError("confirmation_expired", "本机确认超时，未执行。") from None
        except (OSError, ValueError, subprocess.CalledProcessError):
            raise MailError(
                "confirmation_unavailable",
                "无法打开本机确认窗口，未执行。请检查桌面会话、Python Tk 界面和弹窗权限。",
            ) from None

    def approve(
        self, action: str, account: str, preview: dict, *, remember: str | None = None
    ) -> int | None:
        request = {"action": action, "account": account, "preview": preview}
        if remember:
            request["remember"] = {"label": remember}
        result = self._request(request)
        if not isinstance(result, dict) or result.get("decision") != "approve":
            raise MailError("cancelled", "用户取消操作，未执行。")
        if "remember_days" not in result:
            return None
        days = result["remember_days"]
        if not remember or type(days) is not int or days not in (0, 30, 90, 365):
            raise MailError("invalid_confirmation", "本机授权选项无效，未执行。")
        return days

    def choose(self) -> list[Path]:
        result = self._request({"action": "choose_files"})
        if not result.get("paths"):
            raise MailError("cancelled", "未选择文件。")
        return [Path(p) for p in result["paths"]]
