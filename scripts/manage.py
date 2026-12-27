# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Install in the active Codex home, then use the installed launcher's locked runtime."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = ROOT / "plugins" / "qq-mail"
PLUGIN = "qq-mail@qq-mail-local"
MARKETPLACE = "qq-mail-local"


@cache
def command(tool: str) -> str:
    exe = shutil.which(tool)
    if not exe and tool == "codex" and sys.platform == "win32":
        # The Microsoft Store app bundles the CLI but does not always add it
        # to Explorer's PATH. Resolve the signed app family for this user.
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        lookup = (
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
            "Get-AppxPackage -Name OpenAI.Codex | "
            "Where-Object PackageFamilyName -eq 'OpenAI.Codex_2p2nqsd0c76g0' | "
            "Select-Object -First 1 -ExpandProperty InstallLocation"
        )
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", lookup],
            capture_output=True,
            encoding="utf-8-sig",
            errors="replace",
            timeout=12,
            check=False,
        )
        base = Path(result.stdout.strip())
        candidate = base / "app/resources/codex.exe"
        if result.returncode == 0 and base.is_absolute() and candidate.is_file():
            exe = str(candidate)
    if not exe:
        raise RuntimeError(f"找不到 {tool}。请先安装并确保当前终端可以运行它。")
    return exe


def codex(*args: str, quiet: bool = False) -> dict:
    proc = subprocess.run(
        [command("codex"), *args, "--json"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL if quiet else None,
        encoding="utf-8",
        check=True,
    )
    return json.loads(proc.stdout)


def matches_source(cfg: dict) -> bool:
    """Compare local plugin files before starting a credential-bearing process."""
    try:
        transport = cfg["transport"]
        if not cfg["enabled"] or transport["command"] != "uv":
            return False
        location = Path(transport["env"]["PLUGIN_ROOT"]).resolve(strict=True)
        files = [
            *ORIGIN.glob("*.json"),
            *ORIGIN.glob("*.toml"),
            ORIGIN / "uv.lock",
            *ORIGIN.glob("src/qqmail/*.py"),
            *ORIGIN.glob("skills/*/SKILL.md"),
        ]
        for source in files:
            installed = location / source.relative_to(ORIGIN)
            if not installed.resolve(strict=True).is_relative_to(location):
                return False
            if source.read_bytes() != installed.read_bytes():
                return False
        return True
    except (KeyError, TypeError, OSError):
        return False


def register() -> dict:
    result = codex("plugin", "marketplace", "add", str(ROOT))
    if result.get("marketplaceName") != MARKETPLACE:
        raise RuntimeError("插件来源不匹配，已停止。")
    if not Path(result["installedRoot"]).samefile(ROOT):
        raise RuntimeError("已有同名市场指向其他目录，请先核对原来源。")
    # An active STDIO session may keep Windows handles open. An identical
    # install needs no cache replacement and must not disrupt other sessions.
    try:
        existing = codex("mcp", "get", "qq-mail", quiet=True)
    except subprocess.CalledProcessError:
        existing = {}
    if matches_source(existing):
        return existing
    try:
        info = codex("plugin", "add", PLUGIN)
    except subprocess.CalledProcessError:
        raise RuntimeError("插件安装未完成。若 Windows 提示缓存占用，请退出 Codex 后重试。") from None
    if info.get("pluginId") != PLUGIN:
        raise RuntimeError("安装返回了其他插件，请检查。")
    return codex("mcp", "get", "qq-mail")


def manage(argv: list[str]) -> int:
    if not argv or argv[0] in ("--help", "-h"):
        print(
            "python scripts/manage.py install | setup | configure | permissions | doctor | logout | uninstall"
        )
        return 0
    action = argv[0]
    if action == "uninstall":
        codex("plugin", "remove", PLUGIN)
        codex("plugin", "marketplace", "remove", MARKETPLACE)
        print("插件已移除。卸载会保留系统凭据和本机授权，如有需要请提前执行 logout。")
        return 0
    uv = command("uv")
    if action == "install":
        cfg = register()
        print("QQ Mail 已注册，正在准备锁定版本的 Python 环境。", flush=True)
        argv = ["doctor"]
    elif action in {"setup", "configure", "permissions", "doctor", "logout"}:
        cfg = codex("mcp", "get", "qq-mail")
    else:
        raise RuntimeError("不支持的管理操作。请查看 --help。")
    if not matches_source(cfg):
        raise RuntimeError("本机插件与源码不一致或尚未启用。请核对来源后重新执行 install。")
    transport = cfg["transport"]
    location = Path(transport["env"]["PLUGIN_ROOT"]).resolve(strict=True)
    version = json.loads((ORIGIN / "plugin.json").read_text(encoding="utf-8"))["version"]
    environment = dict(os.environ)
    # Do not change the user's active project environment when running management commands.
    data = Path(transport["env"]["PLUGIN_DATA"])
    venv = data / f"venv-{version}"
    if (
        not data.is_absolute()
        or Path(transport["env"]["UV_PROJECT_ENVIRONMENT"]) != venv
        or Path(transport["cwd"]) != data
    ):
        raise RuntimeError("Codex 未正确展开本机运行路径。请检查版本及插件配置。")
    data.mkdir(mode=0o700, exist_ok=True, parents=True)
    environment["UV_PROJECT_ENVIRONMENT"] = str(venv)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONUTF8"] = "1"
    args = ["run", "--quiet", "--frozen", "--no-dev", "--python", "3.12", "--project", str(location)]
    result = subprocess.run(
        [uv, *args, "python", "-I", "-B", "-m", "qqmail", *argv],
        cwd=data,
        env=environment,
        check=False,
    )
    if action == "install" and result.returncode == 0:
        print(
            "已就绪。已绑定邮箱可直接新开 Codex 会话。首次绑定请运行 python scripts/manage.py setup --guide。"
        )
    return result.returncode


if __name__ == "__main__":
    try:
        raise SystemExit(manage(sys.argv[1:]))
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        print("未完成操作。请核对 Codex CLI 版本、插件来源、目录权限和 uv 环境。", file=sys.stderr)
        raise SystemExit(1) from None
