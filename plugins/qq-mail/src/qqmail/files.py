"""Opt-in local file selection, short-lived immutable handles and safe downloads."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import secrets
import stat
import subprocess
import sys
import time
from pathlib import Path

from .contracts import Attachment, MailError

MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_FILES = 20
LIFETIME = 15 * 60
_SAFE_EXTENSIONS = {
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".bmp",
    ".txt",
    ".csv",
    ".tsv",
    ".json",
    ".docx",
    ".xlsx",
    ".pptx",
    ".mp3",
    ".mp4",
    ".wav",
    ".m4a",
    ".mov",
    ".zip",
    ".gz",
    ".7z",
    ".md",
    ".ics",
    ".eml",
    ".odt",
    ".ods",
    ".odp",
}


def metadata(attachment: Attachment) -> dict:
    return {
        "filename": attachment.name,
        "size_bytes": len(attachment.data),
        "content_type": attachment.content_type,
    }


def _document(data: bytes, kind: str) -> dict:
    if len(data) > 12 * 1024 * 1024:
        raise MailError("preview_too_large", "文档预览上限为 12 MiB，可改用下载或分段读取。")
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).with_name("_extract.py")), kind],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return json.loads(result.stdout)
    except (subprocess.SubprocessError, OSError, ValueError):
        raise MailError(
            "preview_unavailable", "文档被加密、格式异常或超出预览资源限制。仍可下载原件。"
        ) from None


def view(attachment: Attachment, offset: int, limit: int, encoding: str) -> dict:
    """Raw chunks are indexed in bytes. Text chunks never split a Unicode character."""
    data = attachment.data
    kind = Path(attachment.name).suffix.lower().lstrip(".")
    if data.startswith(b"%PDF-"):
        kind = "pdf"
    is_doc = kind in {"docx", "xlsx", "pptx", "pdf"}
    if encoding == "auto":
        encoding = (
            "document"
            if is_doc
            else "text"
            if (
                attachment.content_type.startswith("text/")
                or attachment.content_type in {"application/json", "application/xml"}
            )
            else "base64"
        )
    info = {**metadata(attachment), "offset": offset, "encoding": encoding}
    if encoding == "document":
        if not is_doc:
            raise MailError("unsupported", "文档预览仅支持 PDF、DOCX、PPTX 和 XLSX。")
        preview = _document(data, kind)
        data = preview["text"]
        info.update(truncated=preview["truncated"], format=kind, text_found=bool(data.strip()))
    elif encoding == "text":
        try:
            data = data.decode("utf-8-sig")
        except UnicodeError:
            data = data.decode("gb18030", errors="replace")
    if offset > len(data):
        raise MailError("invalid_offset", "偏移超过附件长度。")
    part = data[offset : offset + limit]
    end = offset + len(part)
    if isinstance(part, bytes):
        info.update(
            offset_unit="bytes",
            returned_bytes=len(part),
            content=base64.b64encode(part).decode("ascii"),
        )
    else:
        info.update(offset_unit="characters", returned_characters=len(part), content=part)
    return {**info, "next_offset": end if end < len(data) else None}


def _reparse(path: Path) -> bool:
    return path.is_symlink() or bool(
        getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _read_selected(path: Path, remaining: int) -> Attachment:
    try:
        if not path.is_absolute() or not path.is_file() or _reparse(path):
            raise MailError("unsafe_file", "请选择本地常规文件。")
        if path.stat().st_size > remaining:
            raise MailError("attachment_limit", "附件总大小不能超过 20 MiB。")
        with path.open("rb") as fh:
            data = fh.read(remaining + 1)
        if len(data) > remaining:
            raise MailError("attachment_limit", "附件总大小不能超过 20 MiB。")
        return Attachment(
            path.name, mimetypes.guess_type(path.name)[0] or "application/octet-stream", data
        )
    except OSError:
        raise MailError("file_unavailable", "无法读取所选文件。") from None


class LocalFiles:
    def __init__(self):
        self._files: dict[str, tuple[float, Attachment, Path]] = {}

    def expire(self) -> None:
        now = time.monotonic()
        self._files = {k: v for k, v in self._files.items() if v[0] > now}

    def add(self, paths: list[Path]) -> list[dict]:
        if not 1 <= len(paths) <= MAX_FILES:
            raise MailError("attachment_limit", "每次可选择 1 到 20 个文件。")
        self.expire()
        remaining = MAX_ATTACHMENT_BYTES
        added: dict[str, tuple[float, Attachment, Path]] = {}
        for path in paths:
            item = _read_selected(path, remaining)
            remaining -= len(item.data)
            added["f_" + secrets.token_urlsafe(18)] = (time.monotonic() + LIFETIME, item, path)
        if (
            len(self._files) + len(added) > 60
            or sum(len(file.data) for _, file, _ in self._files.values())
            > MAX_ATTACHMENT_BYTES + remaining
        ):
            raise MailError("staging_full", "临时附件区已满。请等待旧引用过期或重新启动连接器。")
        self._files.update(added)
        return [{"file_id": key, **metadata(file)} for key, (_, file, _) in added.items()]

    def get(self, file_id: str) -> Attachment:
        return self.selected(file_id)[0]

    def selected(self, file_id: str) -> tuple[Attachment, Path]:
        """Only the local confirmation window receives the selected source path."""
        self.expire()
        if file_id not in self._files:
            raise MailError("stale_file", "附件引用已过期，请重新选择。")
        _, file, path = self._files[file_id]
        return file, path


def safe_download_name(name: str) -> str:
    # Drop all path semantics, device names, bidi controls, ADS and executable suffixes.
    name = re.split(r"[\\/]", name)[-1]
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]', "_", name)
    name = name.strip(" .")[:90].rstrip(" .") or "attachment"
    while len(name.encode("utf-8")) > 180:
        name = name[:-1]
    if Path(name).suffix.lower() not in _SAFE_EXTENSIONS:
        name += ".download"
    return secrets.token_hex(5) + "-" + name


def download(root: Path, filename: str, data: bytes) -> Path:
    if not root.is_absolute() or not filename or any(x in filename for x in ("/", "\\", ":", "\x00")):
        raise MailError("unsafe_download", "下载路径无效。")
    try:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if _reparse(root) or not root.is_dir():
            raise MailError("unsafe_download", "下载目录不可为链接。")
        target = root / filename
        with open(target, "xb", opener=_private_opener) as out:
            out.write(data)
        return target
    except OSError:
        raise MailError("download_failed", "无法创建下载文件，请检查目录和磁盘空间。") from None


def _private_opener(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)
