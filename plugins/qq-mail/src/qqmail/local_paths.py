"""Metadata-only previews of untrusted attachment paths. Read only after local approval."""

from __future__ import annotations

import mimetypes
import os
import re
import stat
import sys
import unicodedata
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from .contracts import Attachment, MailError
from .files import MAX_ATTACHMENT_BYTES

_DEVICE = re.compile(r"(?:con|prn|aux|nul|clock\$|conin\$|conout\$|com[0-9]|lpt[0-9]) *(\.|$)")
_PRIVATE = re.compile(
    r"(?:^|[-._ ])(?:id_(?:rsa|dsa|ecdsa|ed25519)|credentials?|secrets?|passwords?|passwd|"
    r"shadow|auth|tokens?|api[-_]?key|private[-_]?key|keyring|keystore|cookies?|login data|"
    r"local state|ntuser|kubeconfig|known_hosts|authorized_keys)(?:[-._ ]|$)"
)
_UNSAFE_SUFFIX = re.compile(
    r"\.(?:env|pem|key|ppk|p12|pfx|jks|kdbx?|keychain(?:-db)?|gpg|ovpn|rdp|lnk|url|scf|"
    r"desktop|exe|scr|com|cmd|bat|pif|vbs|hta|ps1|msi)(?:\.|$)"
)
_PROTECTED = {
    "qqmailmcp",
    "credentials",
    "keychains",
    "keyrings",
    "gnupg",
    "windows",
    "programdata",
    "system volume information",
    "$recycle.bin",
}
_TYPES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".webp": "image/webp",
}


def _unsafe() -> MailError:
    return MailError("unsafe_file", "请选择无链接、非敏感且已保存在本机的常规文件。")


def _checked_path(value: str) -> Path:
    # Validate the original components before pathlib can collapse "." or redundant separators.
    if type(value) is not str or not value or len(value) > 4096:
        raise _unsafe()
    if os.name == "nt":
        if not re.match(r"^[A-Za-z]:[\\/]", value):
            raise _unsafe()
        raw = re.split(r"[\\/]", value[3:])
    else:
        if not value.startswith("/"):
            raise _unsafe()
        raw = value[1:].split("/")
    parts = [unicodedata.normalize("NFKC", p).casefold() for p in raw]
    for i, part in enumerate(parts):
        if (
            not part
            or part != part.strip()
            or part.endswith(".")
            or any(c in '<>:"/\\|?*' or unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in part)
            or _DEVICE.match(part)
            or re.search(r"~[0-9]+(?:\.|$)", part)
            or part in _PROTECTED
        ):
            raise _unsafe()
        if part.startswith(".") and not (
            part == ".codex"
            and i < len(parts) - 2
            and parts[i + 1] in {"visualizations", "generated_images"}
        ):
            raise _unsafe()
        if part == "appdata" and parts[i + 1 : i + 3] != ["local", "temp"]:
            raise _unsafe()
    if os.name != "nt" and parts[0] in {"proc", "sys", "dev", "etc", "net", "run"}:
        raise _unsafe()
    if _PRIVATE.search(parts[-1]) or _UNSAFE_SUFFIX.search(parts[-1]):
        raise _unsafe()
    return Path(value)


@dataclass(frozen=True)
class _Stamp:
    identity: tuple
    size: int
    times: tuple


def _verify(current: _Stamp, expected: _Stamp) -> None:
    if current != expected:
        raise _unsafe()


if os.name == "nt":
    import ctypes

    import pywintypes
    import win32con
    import win32file as win

    def _change_number(handle) -> int | None:
        # NTFS timestamps can share a tick across rapid rewrites. Ask for the current
        # file's USN, never the volume journal. Non-NTFS volumes may not support it.
        try:
            record = win.DeviceIoControl(handle, 0x000900EB, b"\x02\0\x02\0", 1024)
        except pywintypes.error:
            return None
        if len(record) >= 32 and record[4:6] == b"\x02\0":
            return int.from_bytes(record[24:32], "little")
        return None

    def _win_stamp(handle, identity: tuple) -> _Stamp:
        info = win.GetFileInformationByHandle(handle)
        if info[7] != 1 or info[0] & (
            stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM
        ):
            raise _unsafe()
        # Preserve the full 100 ns change/write times. pywin32's datetime rounds to milliseconds.
        basic = (ctypes.c_int64 * 5)()
        if not ctypes.windll.kernel32.GetFileInformationByHandleEx(
            ctypes.c_void_p(int(handle)), win.FileBasicInfo, ctypes.byref(basic), ctypes.sizeof(basic)
        ):
            raise _unsafe()
        return _Stamp(
            identity + ((info[4], info[8], info[9]),),
            (info[5] << 32) | (info[6] & 0xFFFFFFFF),
            (basic[0], basic[2], basic[3], _change_number(handle)),
        )

    def _access(path: Path, expected: _Stamp | None) -> _Stamp | bytes:
        if win.GetDriveType(path.anchor) not in (2, 3, 5, 6):  # Local removable, fixed, CD or RAM.
            raise _unsafe()
        identity = ()
        # Keep ancestors open without FILE_SHARE_DELETE until the last operation completes.
        with ExitStack() as stack:
            for current in (*reversed(path.parents), path):
                leaf = current == path
                reading = leaf and expected is not None
                handle = win.CreateFile(
                    str(current),
                    win32con.GENERIC_READ if reading else 0x80,  # FILE_READ_ATTRIBUTES
                    win32con.FILE_SHARE_READ if reading else 3,  # FILE_SHARE_READ | FILE_SHARE_WRITE
                    None,
                    win32con.OPEN_EXISTING,
                    win.FILE_FLAG_OPEN_REPARSE_POINT | win.FILE_FLAG_BACKUP_SEMANTICS | 0x00100000,
                    None,  # OPEN_NO_RECALL prevents fetching archived data.
                )
                stack.callback(handle.Close)
                info = win.GetFileInformationByHandle(handle)
                attributes = info[0]
                if bool(attributes & stat.FILE_ATTRIBUTE_DIRECTORY) == leaf:
                    raise _unsafe()
                # Offline, recall-on-open and recall-on-data-access can cause network I/O.
                if attributes & (stat.FILE_ATTRIBUTE_OFFLINE | 0x40000 | 0x400000):
                    raise _unsafe()
                if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    tag = win.GetFileInformationByHandleEx(handle, win.FileAttributeTagInfo)[
                        "ReparseTag"
                    ]
                    if tag & 0xFFFF0FFF != 0x9000001A:  # Only fully hydrated CLOUD / CLOUD_1..F.
                        raise _unsafe()
                # Reject SUBST, short names and redirection, even if the drive looks local.
                actual = win.GetFinalPathNameByHandle(handle, 2)  # VOLUME_NAME_NT
                match = re.fullmatch(r"\\Device\\HarddiskVolume[0-9]+(\\.*)", actual, re.IGNORECASE)
                if not match or match[1].lower() != str(current)[2:].lower():
                    raise _unsafe()
                if not leaf:
                    identity += ((info[4], info[8], info[9]),)
            stamp = _win_stamp(handle, identity)
            if expected is None:
                return stamp
            _verify(stamp, expected)
            _, data = win.ReadFile(handle, stamp.size + 1)
            _verify(_win_stamp(handle, identity), expected)
            return data

    _FILE_ERRORS = (OSError, ValueError, OverflowError, pywintypes.error)

else:

    def _linux_mounts() -> set[bytes]:
        # Only kernel metadata. Calling statfs on a network mount can contact its server.
        local = (
            b"ext2 ext3 ext4 xfs btrfs tmpfs overlay zfs f2fs vfat exfat ntfs ntfs3 iso9660 udf".split()
        )
        with open("/proc/self/mountinfo", "rb") as mounts:
            return {
                row.partition(b" ")[0]
                for row in mounts
                if row.partition(b" - ")[2].partition(b" ")[0] in local
            }

    def _local_mount(fd: int, mounts: set[bytes] | None) -> None:
        if mounts is not None:
            # O_PATH does not activate automounts. Validate each mount before descending.
            with open(f"/proc/self/fdinfo/{fd}", "rb") as metadata:
                if not any(row[7:].strip() in mounts for row in metadata if row.startswith(b"mnt_id:")):
                    raise _unsafe()
        elif sys.platform == "darwin" and not os.fstatvfs(fd).f_flag & 0x1000:  # MNT_LOCAL
            raise _unsafe()

    def _posix_stamp(info: os.stat_result, identity: tuple) -> _Stamp:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _unsafe()
        return _Stamp(
            identity + ((info.st_dev, info.st_ino),),
            info.st_size,
            (info.st_mtime_ns, info.st_ctime_ns),
        )

    def _access(path: Path, expected: _Stamp | None) -> _Stamp | bytes:
        with ExitStack() as stack:
            directory = None
            identity = ()
            mounts = _linux_mounts() if sys.platform.startswith("linux") else None
            flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
            for part in path.parts[:-1]:
                directory = os.open(part, flags, dir_fd=directory)
                stack.callback(os.close, directory)
                _local_mount(directory, mounts)
                info = os.fstat(directory)
                identity += ((info.st_dev, info.st_ino),)
            if hasattr(os, "O_PATH"):
                leaf = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
                stack.callback(os.close, leaf)
                _local_mount(leaf, mounts)
                info = os.fstat(leaf)
            else:
                info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            stamp = _posix_stamp(info, identity)
            if expected is None:
                return stamp
            _verify(stamp, expected)
            fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                _verify(_posix_stamp(os.fstat(fd), identity), expected)
                data = stream.read(stamp.size + 1)
                _verify(_posix_stamp(os.fstat(fd), identity), expected)
                return data

    _FILE_ERRORS = (OSError, ValueError, OverflowError)


def _limit(size: int, remaining: int) -> None:
    if type(remaining) is not int or not 0 <= size <= min(remaining, MAX_ATTACHMENT_BYTES):
        raise MailError("attachment_limit", "附件总大小不能超过 20 MiB。")


@dataclass(frozen=True)
class LocalPath:
    path: Path = field(repr=False)
    size: int
    content_type: str
    _stamp: _Stamp = field(repr=False)

    def read(self, remaining: int) -> Attachment:
        _limit(self.size, remaining)
        try:
            data = _access(self.path, self._stamp)
            if (
                not isinstance(data, bytes)
                or len(data) != self.size
                or _access(self.path, None) != self._stamp
            ):
                raise _unsafe()
        except (MailError, *_FILE_ERRORS):
            raise MailError("file_changed", "附件已变化或不可用，请核对文件后重新确认。") from None
        return Attachment(self.path.name, self.content_type, data)


def inspect_path(value: str) -> LocalPath:
    path = _checked_path(value)
    try:
        stamp = _access(path, None)
    except _FILE_ERRORS:
        raise MailError("file_unavailable", "无法安全检查本机附件，请核对文件及权限。") from None
    _limit(stamp.size, MAX_ATTACHMENT_BYTES)
    suffix = path.suffix.lower()
    kind = _TYPES.get(suffix) or mimetypes.types_map.get(suffix, "application/octet-stream")
    return LocalPath(path, stamp.size, kind, stamp)
