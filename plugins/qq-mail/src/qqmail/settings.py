"""Local configuration and explicit OS credential backends. No fallback to files."""

from __future__ import annotations

import os
import re
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Literal

from platformdirs import user_config_path, user_data_path, user_downloads_path
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .contracts import MailError

SERVICE = "QQ Mail MCP"
ROLE_NAMES = ("drafts", "sent", "trash", "junk", "archive")
_ADDRESS = re.compile(r"[a-zA-Z0-9_+.-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+\Z")
_INVISIBLE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def config_dir() -> Path:
    return user_config_path("QQMailMCP", appauthor=False)


def state_dir() -> Path:
    return user_data_path("QQMailMCP", appauthor=False)


def download_dir() -> Path:
    return user_downloads_path() / "QQ Mail"


def safe_name(name: str) -> str:
    if not name.strip() or _INVISIBLE.search(name) or len(name.encode()) > 512:
        raise ValueError("无效文件夹名。")
    return name


def mailbox(value: str) -> str:
    value = value.strip().lower()
    if not _ADDRESS.fullmatch(value) or len(value) > 254 or value.startswith(".") or ".." in value:
        raise ValueError("请填写完整邮箱地址。")
    return value


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    address: str
    aliases: list[str] = Field(default_factory=list, max_length=20)
    folders: dict[str, str] = Field(default_factory=dict)
    read_only: bool = False
    sent_copy: Literal["auto", "append"] = "auto"

    @field_validator("address")
    @classmethod
    def valid_address(cls, value: str) -> str:
        value = mailbox(value)
        if value.split("@")[1] not in {"qq.com", "vip.qq.com", "foxmail.com"}:
            raise ValueError("仅支持个人 QQ 邮箱及其 foxmail.com、vip.qq.com 地址。")
        return value

    @field_validator("aliases")
    @classmethod
    def valid_aliases(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(mailbox(v) for v in values))

    @model_validator(mode="after")
    def valid_folders(self) -> Profile:
        for role, name in self.folders.items():
            if role not in ROLE_NAMES or safe_name(name).casefold() == "inbox":
                raise ValueError("无效的系统文件夹映射。")
        if len({v.casefold() for v in self.folders.values()}) != len(self.folders):
            raise ValueError("不同用途不能映射到相同的文件夹。")
        return self

    @property
    def identities(self) -> list[str]:
        return list(dict.fromkeys([self.address, *self.aliases]))

    def choose_sender(self, requested: str | None = None) -> str:
        address = self.address if requested is None else requested.strip().lower()
        if address not in self.identities:
            raise MailError(
                "sender_not_allowed", "发件身份未在本地配置。请检查 list_sending_addresses。"
            )
        return address


def read_profile() -> Profile:
    try:
        return Profile.model_validate_json((config_dir() / "profile.json").read_bytes())
    except FileNotFoundError:
        raise MailError(
            "not_configured",
            "请在安装目录的本机终端运行 python scripts/manage.py setup。不要在聊天中输入授权码。",
        ) from None
    except (OSError, ValidationError):
        raise MailError("invalid_config", "本地配置不可用。请使用 qq-mail setup 重新配置。") from None


def save_profile(profile: Profile) -> None:
    directory = config_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="wb", dir=directory, delete=False) as fh:
        temp = Path(fh.name)
        fh.write(profile.model_dump_json(indent=2).encode("utf-8"))
    try:
        os.replace(temp, directory / "profile.json")
    finally:
        temp.unlink(missing_ok=True)


def _backend():
    # Ignore environment-specified third-party keyrings, including plaintext backends.
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring as Backend
    elif sys.platform == "darwin":
        from keyring.backends.macOS import Keyring as Backend
    elif sys.platform.startswith("linux"):
        from keyring.backends.SecretService import Keyring as Backend
    else:
        raise MailError("keyring_unavailable", "本平台缺少受支持的系统凭据库。")
    return Backend()


def _keyring_error() -> MailError:
    return MailError("keyring_unavailable", "系统凭据库未解锁或不可用。请检查本机登录及密钥环。")


def load_secret(address: str) -> str:
    try:
        value = _backend().get_password(SERVICE, address)
    except Exception:  # noqa: BLE001 - platform-specific keyring errors may contain secrets
        raise _keyring_error() from None
    if not value:
        raise MailError(
            "not_configured", "授权码未配置，请在安装目录本机运行 python scripts/manage.py setup。"
        )
    return value


def save_secret(address: str, value: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9]{16}", value):
        raise MailError("invalid_credential", "需要 QQ 邮箱专用的 16 位授权码。")
    try:
        backend = _backend()
        backend.set_password(SERVICE, address, value)
        if not secrets.compare_digest(backend.get_password(SERVICE, address) or "", value):
            raise _keyring_error()
    except Exception:  # noqa: BLE001 - never forward native credential exceptions
        raise _keyring_error() from None


def forget(profile: Profile) -> None:
    from .permissions import GrantStore

    try:
        backend = _backend()
        if backend.get_password(SERVICE, profile.address) is not None:
            backend.delete_password(SERVICE, profile.address)
    except Exception:  # noqa: BLE001 - never forward native credential exceptions
        raise _keyring_error() from None
    (config_dir() / "profile.json").unlink(missing_ok=True)
    try:
        grants = GrantStore(config_dir(), profile.address)
        if grants.path.exists():
            grants.clear()
    except MailError:
        raise MailError(
            "permissions_unavailable",
            "本机凭据和配置已移除。长期授权文件异常，重新绑定前请检查本机 permissions.db。",
        ) from None
