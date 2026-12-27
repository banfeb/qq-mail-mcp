"""The model-facing contract never accepts credentials, raw MIME or filesystem paths."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .queries import SearchFilter

MessageId = Annotated[
    str, Field(pattern=r"^m_[A-Za-z0-9_-]{24}$", description="搜索或读信返回的本次会话邮件 ID。")
]
FileId = Annotated[str, Field(pattern=r"^f_[A-Za-z0-9_-]{24}$")]
PartId = Annotated[str, Field(pattern=r"^[0-9]{1,5}(\.[0-9]{1,5}){0,24}$")]
Line = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^[^\r\n\x00]+$")]
Addresses = Annotated[list[Line], Field(max_length=100)]
Mode = Literal["headers", "text", "html", "full"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Search(Input):
    filters: SearchFilter = Field(
        default_factory=SearchFilter, description="全部条件取交集，默认 INBOX。"
    )
    max_results: int = Field(20, ge=1, le=100)
    next_page_token: str | None = Field(
        None, min_length=1, max_length=256, description="下一页须保持原筛选条件。"
    )


class ReadWindow(Input):
    mode: Mode = Field("text", description="headers 只读邮件头，full 含安全 HTML 和 MIME 结构。")
    max_chars: int = Field(16_000, ge=1, le=100_000)
    offset: int = Field(
        0, ge=0, le=33_554_432, description="续读纯文本请用 mode=text 并传上次返回的 next_offset。"
    )

    @model_validator(mode="after")
    def text_continuation(self):
        if self.offset and self.mode != "text":
            raise ValueError("续读只支持 text 模式。")
        return self


class Read(ReadWindow):
    message_id: MessageId


class ReadBatch(Input):
    message_ids: list[MessageId] = Field(min_length=1, max_length=30)
    mode: Mode = "text"
    max_chars: int = Field(8_000, ge=1, le=100_000)


class Thread(Input):
    message_id: MessageId
    max_messages: int = Field(10, ge=1, le=30)
    max_chars: int = Field(4_000, ge=1, le=50_000)


class Threads(Input):
    message_ids: list[MessageId] = Field(min_length=1, max_length=10)
    max_messages: int = Field(10, ge=1, le=30)
    max_chars: int = Field(4_000, ge=1, le=50_000)


class Part(Input):
    message_id: MessageId
    attachment_id: PartId


class ReadPart(Part):
    offset: int = Field(0, ge=0, le=33_554_432)
    limit: int = Field(
        16_384,
        ge=1,
        le=65_536,
        description="文本或文档按字符，其余按字节分页。用返回的 next_offset 续读。",
    )
    encoding: Literal["auto", "text", "document", "base64"] = "auto"


class LocalFile(Input):
    file_id: FileId


class NewFolder(Input):
    name: Line


class Targets(Input):
    message_ids: list[MessageId] | None = Field(None, min_length=1, max_length=100)
    filters: SearchFilter | None = Field(
        None, description="与 message_ids 二选一。筛选不完整时不执行。"
    )
    preview_only: bool = Field(
        False, description="仅查看计划和适用的确认方式，不弹窗或执行。实际操作会重新筛选。"
    )
    require_confirmation: bool = Field(
        False, description="本次强制本人确认。false 仍受本机授权范围限制，无法授予权限。"
    )

    @model_validator(mode="after")
    def one_source(self):
        if (self.message_ids is None) == (self.filters is None):
            raise ValueError("请指定一组邮件 ID 或一组搜索条件。")
        return self


class Move(Targets):
    destination: Line


class MarkRead(Targets):
    read: bool


class MarkStar(Targets):
    starred: bool


class ListDrafts(Input):
    max_results: int = Field(20, ge=1, le=100)
    next_page_token: str | None = Field(None, min_length=1, max_length=256)


class ReadDraft(ReadWindow):
    draft_id: MessageId
    mode: Mode = "full"


class Content(Input):
    from_address: Line | None = Field(None, description="仅限本地配置的发件地址。")
    to: Addresses | None = None
    cc: Addresses | None = None
    bcc: Addresses | None = None
    subject: str | None = Field(None, max_length=998, pattern=r"^[^\r\n\x00]*$")
    text: str | None = Field(
        None, max_length=200_000, description="新撰纯文本。原信由服务器引用，勿复制凭证。"
    )
    html: str | None = Field(None, max_length=200_000, description="新撰 HTML，将进行安全清洗。")
    attachments: list[LocalFile | Part] = Field(
        default_factory=list,
        max_length=20,
        description="来自 select_attachments 的 file_id，或 message_id 和 attachment_id。不可提供本地路径。",
    )

    def fields(self) -> dict:
        return self.model_dump(
            include={"to", "cc", "bcc", "subject", "text", "html"}, exclude_none=True
        )


class Compose(Content):
    reply_message_id: MessageId | None = Field(
        None, description="原邮件 ID。默认依据 Reply-To 或 From 回复。"
    )
    reply_all: bool = False
    quote_parent: bool = True

    @model_validator(mode="after")
    def reply_context(self):
        if self.reply_all and not self.reply_message_id:
            raise ValueError("回复全部需要指定原邮件。")
        return self


class PatchDraft(Compose):
    draft_id: MessageId
    keep_attachments: bool = Field(
        True, description="默认保留旧附件并追加。设为 false 可替换或移除旧附件。"
    )


class SendDraft(Input):
    draft_id: MessageId
    from_address: Line | None = None


class Forward(Content):
    message_ids: list[MessageId] = Field(
        min_length=1, max_length=10, description="每封原信单独转发，附带清除密送头的原邮件及附件。"
    )
