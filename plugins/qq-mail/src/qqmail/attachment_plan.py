"""Bind proposed local files to a single human-approved send or draft operation."""

from __future__ import annotations

from dataclasses import dataclass, field

from . import inputs
from .context import Context
from .contracts import Attachment, MailError
from .files import MAX_ATTACHMENT_BYTES
from .local_paths import LocalPath, inspect_path
from .mime import get_attachment


def mail_part(ctx: Context, part: inputs.Part) -> Attachment:
    return get_attachment(ctx.fetch(ctx.refs.resolve(part.message_id)).raw, part.attachment_id)


@dataclass
class AttachmentPlan:
    """Keep mixed inputs ordered. No handles to path attachments escape the call."""

    ready: list[Attachment] = field(default_factory=list, repr=False)
    pending: list[LocalPath | Attachment] = field(default_factory=list, repr=False)
    sources: list[dict] = field(default_factory=list, repr=False)

    @classmethod
    def prepare(cls, ctx: Context, items: inputs.Attachments) -> AttachmentPlan:
        plan = cls()
        defer = any(isinstance(item, inputs.PathFile) for item in items)
        remaining = MAX_ATTACHMENT_BYTES
        paths = set()
        for item in items:
            file: LocalPath | Attachment
            if isinstance(item, inputs.PathFile):
                file = inspect_path(item.local_path)
                path, size, source = file.path, file.size, "本次授权读取"
            elif isinstance(item, inputs.LocalFile):
                file, path = ctx.files.selected(item.file_id)
                size, source = len(file.data), "已选择的文件快照"
            else:
                file = mail_part(ctx, item)
                path, size, source = None, len(file.data), ""
            remaining -= size
            if remaining < 0:
                raise MailError("attachment_limit", "附件总大小不能超过 20 MiB。")
            if path is not None:
                if path in paths:
                    raise MailError("duplicate_attachment", "同一个本机文件只能附加一次。")
                paths.add(path)
                plan.sources.append(
                    {"名称": path.name, "字节": size, "完整路径": str(path), "来源": source}
                )
            if defer:
                plan.pending.append(file)
            else:
                assert isinstance(file, Attachment)
                plan.ready.append(file)
        return plan

    def describe(self, preview: dict) -> None:
        """Show the complete list including any retained draft or forwarded attachments."""
        if not self.pending:
            return
        rows = preview["附件"]
        for file in self.pending:
            if isinstance(file, LocalPath):
                name, size = file.path.name, file.size
            else:
                name, size = file.name, len(file.data)
            rows.append({"名称": name, "类型": file.content_type, "字节": size})
        if any(r["字节"] is None for r in rows):
            raise MailError("invalid_attachment", "无法核实原附件，未执行。")
        if sum(r["字节"] for r in rows) > MAX_ATTACHMENT_BYTES:
            raise MailError("attachment_limit", "含原附件的总大小不能超过 20 MiB。")

    def approve(self, ctx: Context, action: str, preview: dict) -> list[Attachment]:
        # Only the local UI receives paths. Its decision binds the complete message,
        # recipients and the exact file versions. A path argument alone grants nothing.
        if self.sources:
            preview["本机附件"] = self.sources
        ctx.approve(action, preview)
        materialized = []
        remaining = MAX_ATTACHMENT_BYTES
        for item in self.pending:
            if isinstance(item, LocalPath):
                ctx.check_current()
                file = item.read(remaining)
            else:
                file = item
            remaining -= len(file.data)
            materialized.append(file)
        return materialized
