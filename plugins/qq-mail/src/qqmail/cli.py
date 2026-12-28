"""Local-only account management. Passwords never appear on the command line."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import sys
import warnings

from pydantic import ValidationError

from . import __version__, settings
from .contracts import MailError


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qq-mail", description="QQ Mail · 本地个人邮箱连接器", allow_abbrev=False
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="运行 STDIO MCP 服务")
    doctor = sub.add_parser("doctor", help="离线检查安装，按需探测 IMAP 或 SMTP", allow_abbrev=False)
    doctor.add_argument("--probe", action="store_true", help="连接已配置邮箱，只查询协议功能与文件夹")
    doctor.add_argument("--smtp", action="store_true", help="只验证 SMTP 登录，不提交邮件")
    doctor.add_argument("--dialog", action="store_true", help="测试本地确认窗口，不访问邮箱")
    permissions = sub.add_parser("permissions", help="打开本机长期授权管理窗口", allow_abbrev=False)
    alternatives = permissions.add_mutually_exclusive_group()
    alternatives.add_argument("--status", action="store_true", help="离线查看已授权操作摘要")
    alternatives.add_argument("--revoke-all", action="store_true", help="撤销当前账户的所有整理授权")
    for command, help_text in [
        ("setup", "首次绑定 QQ 邮箱或更换授权码"),
        ("configure", "调整目录及权限"),
    ]:
        target = sub.add_parser(command, help=help_text, allow_abbrev=False)
        target.add_argument("--alias", action="append", help="本机允许的发件别名。重复此参数可设置多个")
        target.add_argument("--clear-aliases", action="store_true")
        target.add_argument("--folder", action="append", help="角色=实际文件夹名。留空值可解除该映射")
        target.add_argument("--sent-copy", choices=["auto", "append"], help="仅检测，或未发现时补存")
        target.add_argument("--read-only", action=argparse.BooleanOptionalAction, default=None)
        target.add_argument("--guide", action="store_true", help="登录 IMAP 并交互选择未识别的文件夹")
    sub.add_parser("logout", help="删除本机配置及系统凭据库中的本插件授权码")
    return parser


def _guide(profile: settings.Profile) -> None:
    from .context import Context

    if not sys.stdin.isatty():
        raise MailError("terminal_required", "目录选择需要本人交互终端。")
    ctx = Context(profile)
    try:
        index = ctx.folders()
    finally:
        ctx.close()
    print("IMAP 登录成功。已识别的用途", json.dumps(index.mappings, ensure_ascii=False))
    if not index.issues:
        return
    labels = {
        "drafts": "草稿",
        "sent": "已发送",
        "trash": "已删除（普通删除）",
        "junk": "垃圾邮件（非普通删除）",
        "archive": "归档",
    }
    available = [
        folder.name
        for folder in index.selectable.values()
        if folder.role is None and folder.name not in index.mappings.values()
    ]
    if not available:
        print("未发现可分配的文件夹。若需归档，可先创建归档夹，再运行 configure --guide。")
        return
    print("只显示待分配的目录。请按网页端的用途核对，直接回车可跳过。")
    for number, folder in enumerate(available, 1):
        print(number, json.dumps(folder, ensure_ascii=False))
    mappings = dict(profile.folders)
    for role in index.issues:
        while True:
            choice = input(f"{labels[role]} 的编号 > ").strip()
            if not choice:
                break
            if choice.isdigit() and len(choice) <= 6 and 1 <= int(choice) <= len(available):
                name = available[int(choice) - 1]
                if name not in mappings.values():
                    mappings[role] = name
                    break
            print("请输入未使用的目录编号，或按回车跳过。")
    if mappings != profile.folders:
        print("待保存的映射", json.dumps(mappings, ensure_ascii=False))
        if input("确定保存这些映射？[y/N] > ").strip().lower() == "y":
            settings.save_profile(
                settings.Profile.model_validate({**profile.model_dump(), "folders": mappings})
            )
            print("已更新目录映射。")


def _setup(args) -> None:
    try:
        previous = settings.read_profile()
    except MailError as exc:
        if args.command != "setup" or exc.code not in {"not_configured", "invalid_config"}:
            raise
        previous = None
    fields = previous.model_dump() if previous else {}
    if args.command == "setup":
        if not sys.stdin.isatty():
            raise MailError(
                "terminal_required", "请在本人电脑的交互终端配置，禁止通过管道或聊天传入授权码。"
            )
        address = input(
            "个人 QQ 邮箱完整地址" + ("（回车沿用现有账户）" if previous else "") + " > "
        ).strip()
        if previous and address and address.lower() != previous.address:
            raise MailError("account_mismatch", "已配置其他账户。更换前请先运行 logout。")
        if address or not previous:
            fields["address"] = address
    if args.alias and args.clear_aliases:
        raise MailError("invalid_config", "不能同时新增和清空别名。")
    if args.alias or args.clear_aliases:
        fields["aliases"] = args.alias or []
    for item in args.folder or []:
        role, eq, name = item.partition("=")
        if not eq or role not in settings.ROLE_NAMES:
            raise MailError("invalid_config", "支持的目录角色为 drafts、sent、trash、junk、archive。")
        if name:
            fields.setdefault("folders", {})[role] = name
        else:
            fields.setdefault("folders", {}).pop(role, None)
    for option in ("read_only", "sent_copy"):
        if getattr(args, option) is not None:
            fields[option] = getattr(args, option)
    profile = settings.Profile.model_validate(fields)
    if args.command == "setup":
        print("请使用 QQ 邮箱官网生成的 16 位授权码。不要输入 QQ 登录密码。输入时不会回显。")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            code = getpass.getpass("授权码 > ").strip()
        if previous is None:
            # A deleted or invalid profile must never restore grants from an old binding.
            from .permissions import GrantStore

            # Also invalidate a pending first grant (revision 0) in an older window.
            GrantStore(settings.config_dir(), profile.address).clear()
        settings.save_secret(profile.address, code)
        del code
    settings.save_profile(profile)
    print("已保存本机配置。使用 doctor --probe 可只读核实登录并查看目录。")
    if args.guide:
        _guide(profile)


def _doctor(args) -> None:
    from .context import Context
    from .interaction import Desktop
    from .tools import SPECS

    info = {
        "version": __version__,
        "tools": len(SPECS),
        "transport": "stdio",
        "configured": (settings.config_dir() / "profile.json").is_file(),
        "imap": "not_tested",
        "smtp": "not_tested",
    }
    try:
        import tkinter

        info["tk"] = str(tkinter.TkVersion)
    except ImportError:
        info["tk"] = "unavailable"
    if args.dialog:
        Desktop().approve(
            "test_dialog", "离线自检", {"说明": "此测试不会访问邮箱，不会发送或修改任何内容。"}
        )
        info["dialog"] = "approved"
    if args.probe or args.smtp:
        ctx = Context.local()
        try:
            if args.probe:
                folders = ctx.folders()
                info.update(
                    imap=ctx.store.capabilities(),
                    roles=folders.mappings,
                    unresolved_roles=folders.issues,
                    selectable_folders=list(folders.selectable),
                )
            if args.smtp:
                ctx.check_current()
                info["smtp"] = ctx.sender.probe()
        finally:
            ctx.close()
    print(json.dumps(info, indent=2, ensure_ascii=False))


def _permissions(args) -> None:
    from .consent import manage_permissions, summary
    from .context import Context

    ctx = Context.local()
    try:
        if args.status:
            print(json.dumps(summary(ctx), ensure_ascii=False))
        elif args.revoke_all:
            ctx.check_current()
            ctx.grants.clear()
            print("已撤销当前邮箱的全部长期授权，今后的整理操作恢复逐次确认。")
        else:
            try:
                from ._dialog import dialog
            except ImportError:
                raise MailError(
                    "confirmation_unavailable", "长期授权设置需要本机图形桌面和 Python Tk。"
                ) from None
            print(manage_permissions(ctx, dialog))
    finally:
        ctx.close()


def main() -> int:
    logging.disable(logging.CRITICAL)
    args = _parser().parse_args()
    try:
        if args.command == "serve":
            from .server import main as start

            start()
        elif args.command == "doctor":
            _doctor(args)
        elif args.command == "permissions":
            _permissions(args)
        elif args.command in {"setup", "configure"}:
            _setup(args)
        elif args.command == "logout":
            if not sys.stdin.isatty() or input("从本机移除账号和凭据？输入 REMOVE 确认 > ") != "REMOVE":
                raise MailError("cancelled", "已取消。")
            settings.forget(settings.read_profile())
            print("本机凭据已移除。如需彻底撤销授权，请到 QQ 邮箱的授权码管理页面将该码设为失效。")
        return 0
    except MailError as exc:
        print(f"{exc.code} · {exc.message}", file=sys.stderr)
    except ValidationError:
        print("配置无效，请检查邮箱地址、别名及文件夹映射。", file=sys.stderr)
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        print("未完成交互操作。请使用可安全隐藏输入的本机终端。", file=sys.stderr)
    except Exception:  # noqa: BLE001 - keep private configuration and protocol errors out of the terminal
        print("本机操作未完成。请检查系统权限、依赖和网络。", file=sys.stderr)
    return 1
