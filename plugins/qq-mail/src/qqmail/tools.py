"""Explicit tool registry and routing. No reflection or free-form IMAP execution."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import ValidationError

from . import consent, files, inputs, organize, outbox
from .attachment_plan import mail_part
from .context import Context
from .contracts import MailError
from .mime import parse_message
from .queries import SearchFilter


@dataclass(frozen=True)
class Spec:
    name: str
    model: type[inputs.Input]
    description: str
    # read, local, additive, edit or send. Only organization accepts standing consent.
    kind: str = "read"
    results: tuple[str, ...] = ()


_SEARCH = "通过结构化条件查询 QQ 邮箱，默认 INBOX。按相同 filters 继续翻页，即使当前页为空。只覆盖 IMAP 可见范围。"
_TARGETS = (
    "仅在用户明确要求时指定 message_ids 或 filters，限 100 封。preview_only 只预览。"
    "本机长期授权匹配时可直接执行，否则弹窗。require_confirmation=true 强制逐次确认。"
)
_FILES = "用户指定的文件路径已知时直接传 attachments[].local_path，无须选文件。"
_SEND = (
    _FILES
    + "真实外发，最终在本机一次确认收件人、正文和附件。SMTP 受理不保证送达，未知结果禁止自动重试。"
)
_SEARCH_FIELDS = ("message_ids", "messages", "next_page_token", "coverage", "warnings", "partial")
_READ_FIELDS = ("messages", "errors", "partial", "warnings")
_THREAD_FIELDS = ("threads", "coverage", "errors", "partial", "warnings")
_ACTION_FIELDS = ("status", "items", "matched", "changed", "partial", "destination", "authorization")
_SEND_FIELDS = ("status", "accepted_count", "rejected", "sent_copy", "partial")
SPECS = [
    Spec(
        "get_profile",
        inputs.Input,
        "读取当前 QQ 邮箱配置、主地址、只读模式与长期授权摘要。不会返回授权码或测试登录。",
        results=("address", "read_only"),
    ),
    Spec(
        "list_sending_addresses",
        inputs.Input,
        "列出当前登录地址及本机配置的发件别名，SMTP 是否接受别名需实际投递确认。",
        results=("identities",),
    ),
    Spec(
        "get_capabilities",
        inputs.Input,
        "只读连接 IMAP，查看协议扩展、可安全移动能力、目录映射和功能限制。不会试发邮件。",
        results=("imap", "roles", "unresolved_roles"),
    ),
    Spec(
        "list_folders",
        inputs.Input,
        "列出所有邮件夹、总数、未读数和特殊用途映射，计数不可用时返回 null。",
        results=("folders", "roles", "unresolved_roles"),
    ),
    Spec("search_emails", inputs.Search, _SEARCH + "返回摘要和 ID。", results=_SEARCH_FIELDS),
    Spec(
        "search_email_ids",
        inputs.Search,
        _SEARCH + "仅返回邮件 ID 及覆盖信息。",
        results=tuple(k for k in _SEARCH_FIELDS if k != "messages"),
    ),
    Spec(
        "read_email",
        inputs.Read,
        "按 message_id 只读获取一封邮件。支持纯文本、安全 HTML、MIME 结构与附件索引，不标为已读。长信按 next_offset 用 text 模式续读。",
        results=("message",),
    ),
    Spec(
        "batch_read_email",
        inputs.ReadBatch,
        "按顺序读取最多 30 封邮件，逐项返回错误和截断标识。",
        results=_READ_FIELDS,
    ),
    Spec(
        "read_email_thread",
        inputs.Thread,
        "按一封邮件的 ID 从邮件头引用关系重建往来。可能不完整，不可据此自动扩大写操作范围。",
        results=_THREAD_FIELDS,
    ),
    Spec(
        "batch_read_email_threads",
        inputs.Threads,
        "用一组邮件 ID 查找相关会话并去重。检查 coverage 和 partial。",
        results=_THREAD_FIELDS,
    ),
    Spec(
        "read_attachment",
        inputs.ReadPart,
        "分段读取 MIME 附件。自动提取 PDF、DOCX、PPTX、XLSX 的可用文本，其他格式按文本或 base64 读取。不执行附件或访问链接。",
        results=("content", "filename", "encoding", "next_offset"),
    ),
    Spec(
        "download_attachment",
        inputs.Part,
        "确认后将普通 MIME 附件保存到本机下载目录的 QQ Mail 文件夹，使用唯一文件名，不自动打开。",
        "local",
        ("path", "size_bytes"),
    ),
    Spec(
        "select_attachments",
        inputs.Input,
        "仅在用户希望手选或尚未确定文件时打开本机文件选择器，返回临时 file_id。" + _FILES,
        "local",
        ("files", "expires_in_seconds"),
    ),
    Spec(
        "create_folder",
        inputs.NewFolder,
        "在本机确认后创建邮件夹。创建文件夹不会添加 QQ 网页标签。",
        "additive",
        ("folder", "status"),
    ),
    Spec("set_read_state", inputs.MarkRead, "显式标记已读或未读。" + _TARGETS, "edit", _ACTION_FIELDS),
    Spec("set_starred", inputs.MarkStar, "设置或取消 IMAP 星标。" + _TARGETS, "edit", _ACTION_FIELDS),
    Spec(
        "move_emails",
        inputs.Move,
        "将邮件移到指定的现有文件夹，成功后使用新 ID。" + _TARGETS,
        "edit",
        _ACTION_FIELDS,
    ),
    Spec(
        "archive_emails",
        inputs.Targets,
        "移动到映射的归档夹，不自动扩展到整个会话。" + _TARGETS,
        "edit",
        _ACTION_FIELDS,
    ),
    Spec(
        "trash_emails",
        inputs.Targets,
        "普通删除，移动到已删除夹，QQ 可能自动清理。不会永久删除或举报。" + _TARGETS,
        "edit",
        _ACTION_FIELDS,
    ),
    Spec(
        "move_to_junk",
        inputs.Targets,
        "移动到垃圾邮件夹，不代表向腾讯举报。仅在明确要求处理垃圾邮件时使用。" + _TARGETS,
        "edit",
        _ACTION_FIELDS,
    ),
    Spec(
        "list_drafts",
        inputs.ListDrafts,
        "分页查询已映射草稿箱，取得 draft_id。",
        results=("drafts", "next_page_token", "coverage", "partial"),
    ),
    Spec(
        "read_draft",
        inputs.ReadDraft,
        "按草稿 ID 查看已保存的收件人、密送、正文、附件及回复头。长信按 next_offset 用 text 模式续读。",
        results=("draft",),
    ),
    Spec(
        "create_draft",
        inputs.Compose,
        "预览并保存未发送草稿。传 reply_message_id 可回复原信并自动引用上下文。" + _FILES,
        "additive",
        ("draft_id", "status", "partial"),
    ),
    Spec(
        "update_draft",
        inputs.PatchDraft,
        "在本机确认后更新草稿，省略字段保留，正文整体替换。切换回复对象时核对收件人、密送、旧内容及附件。返回新 ID，旧版无法安全移动时报告。"
        + _FILES,
        "edit",
        ("draft_id", "status", "old_draft", "partial"),
    ),
    Spec(
        "send_draft",
        inputs.SendDraft,
        "发送指定草稿，可直接临时追加附件，保留原附件，无需先更新草稿。全部接受后尝试移走已发草稿。"
        + _SEND,
        "send",
        (*_SEND_FIELDS, "draft"),
    ),
    Spec(
        "send_email",
        inputs.Compose,
        "发送新信或通过 reply_message_id 回复。默认引用原信，reply_all 可回复全部。" + _SEND,
        "send",
        _SEND_FIELDS,
    ),
    Spec(
        "forward_emails",
        inputs.Forward,
        "分别转发最多 10 封邮件，原信和附件封装为清除密送头的 EML。" + _SEND,
        "send",
        ("items", "partial"),
    ),
]
REGISTRY = {spec.name: spec for spec in SPECS}


def validate(name: str, arguments: dict) -> inputs.Input:
    spec = REGISTRY.get(name)
    if not spec:
        raise MailError("unknown_tool", "不存在此工具。请获取当前工具列表。")
    try:
        return spec.model.model_validate(arguments)
    except ValidationError as exc:
        # No Pydantic request dump, untrusted field names, or input values.
        problems = exc.errors(include_url=False, include_context=False, include_input=False)
        paths = sorted(
            {str(e["loc"][0]) for e in problems if e["loc"] and e["loc"][0] in spec.model.model_fields}
        )
        suffix = "，请检查 " + "、".join(paths) if paths else "，请检查字段及互斥条件"
        raise MailError("invalid_input", "参数不符合工具定义" + suffix + "。") from None


def _read(ctx: Context, arg: inputs.Read) -> dict:
    result = ctx.queries.read(
        ctx.store, [arg.message_id], mode=arg.mode, max_chars=arg.max_chars, offset=arg.offset
    )
    if not result["messages"]:
        raise MailError(result["errors"][0]["code"], "无法读取这封邮件，请检查引用、邮件大小或刷新。")
    return result["messages"][0]


def dispatch(ctx: Context, name: str, arg: inputs.Input) -> dict:
    ctx.files.expire()
    if name == "get_profile":
        return {
            "address": ctx.profile.address,
            "read_only": ctx.profile.read_only,
            "source": "local_configuration",
            "sent_copy": ctx.profile.sent_copy,
            "standing_permissions": consent.summary(ctx),
        }
    if name == "list_sending_addresses":
        return {
            "identities": [
                {
                    "address": address,
                    "primary": address == ctx.profile.address,
                    "source": "local_configuration",
                    "smtp_verification": "unknown",
                }
                for address in ctx.profile.identities
            ]
        }
    if name == "get_capabilities":
        imap = ctx.store.capabilities()
        index = ctx.folders()
        return {
            "imap": imap,
            "roles": index.mappings,
            "unresolved_roles": index.issues,
            "read_only": ctx.profile.read_only,
            "thread_mode": "reconstructed",
            "history_coverage": "unknown",
            "smtp_status": "not_tested",
            "unsupported": [
                "gmail_multi_labels",
                "label_colors",
                "permanent_delete",
                "cloud_link_fetch",
            ],
            "limits": {"message_mib": 32, "outgoing_attachments_mib": 20, "bulk_count": 100},
        }
    if name == "list_folders":
        return ctx.folders(counts=True).as_result()
    if isinstance(arg, inputs.Search):
        return ctx.queries.search(
            ctx.store,
            arg.filters,
            max_results=arg.max_results,
            next_page_token=arg.next_page_token,
            ids_only=name == "search_email_ids",
        )
    if isinstance(arg, inputs.Read):
        return {"message": _read(ctx, arg)}
    if isinstance(arg, inputs.ReadBatch):
        return ctx.queries.read(ctx.store, arg.message_ids, mode=arg.mode, max_chars=arg.max_chars)
    if isinstance(arg, (inputs.Thread, inputs.Threads)):
        ids = [arg.message_id] if isinstance(arg, inputs.Thread) else arg.message_ids
        return ctx.queries.threads(
            ctx.store, ids, max_messages=arg.max_messages, max_chars=arg.max_chars
        )
    if isinstance(arg, inputs.ReadPart):
        return files.view(mail_part(ctx, arg), arg.offset, arg.limit, arg.encoding)
    if name == "select_attachments":
        ctx.require_write()
        return {"files": ctx.files.add(ctx.ui.choose()), "expires_in_seconds": files.LIFETIME}
    if isinstance(arg, inputs.Part):
        data = mail_part(ctx, arg)
        filename = files.safe_download_name(data.name)
        ctx.approve(name, {"附件": files.metadata(data), "保存位置": str(ctx.downloads / filename)})
        path = files.download(ctx.downloads, filename, data.data)
        return {"path": str(path), **files.metadata(data)}
    if isinstance(arg, inputs.NewFolder):
        return organize.create_folder(ctx, arg)
    if isinstance(arg, inputs.Targets):
        return organize.organize(ctx, name, arg)
    if isinstance(arg, inputs.ListDrafts):
        box = ctx.folders().role("drafts")
        result = ctx.queries.search(
            ctx.store,
            SearchFilter(folders=[box]),
            max_results=arg.max_results,
            next_page_token=arg.next_page_token,
        )
        result["drafts"] = [dict(m, draft_id=m["message_id"]) for m in result.pop("messages")]
        return result
    if isinstance(arg, inputs.ReadDraft):
        item = ctx.draft(arg.draft_id)
        return {
            "draft": {
                "draft_id": arg.draft_id,
                "message_id": arg.draft_id,
                **parse_message(item.raw, mode=arg.mode, max_chars=arg.max_chars, offset=arg.offset),
            }
        }
    if name in {"create_draft", "update_draft"}:
        return outbox.save_draft(ctx, arg)
    if isinstance(arg, inputs.Forward):
        return outbox.forward(ctx, arg)
    if name in {"send_draft", "send_email"}:
        return outbox.send(ctx, arg)
    raise MailError("unsupported", "未支持该操作。")
