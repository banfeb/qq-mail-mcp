# QQ Mail

在 Codex 里用自然语言管理个人 QQ 邮箱。这个第三方项目用 Python 提供 27 个本地 STDIO MCP 工具，通过 IMAP 读信和整理，通过 SMTP 发信。与腾讯及 OpenAI 无隶属关系。

**读取默认保持未读。** 邮件整理默认逐次确认，可在本机为常用操作设置[长期授权](#邮件整理的长期授权)。发送指定文件只需在最后一个窗口核对收件人、正文和附件。支持用新拟的主题、纯文本和 HTML 直接创建草稿。

## 安装

适合有图形桌面的个人电脑。已在 Windows、Python 3.12 和支持 `codex plugin` 的 Codex CLI 上验证安装流程。需要 [Codex CLI](https://developers.openai.com/codex/cli/) 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。在 Windows 上，管理脚本也会尝试使用 Microsoft Store 版 Codex 随附的 CLI。首次安装需要联网下载已锁定的依赖。请将完整项目或完整版 ZIP 解压到长期保留的路径，包括隐藏的 `.agents` 文件夹。

### Windows 快速安装

双击项目根目录的 **`setup.cmd`**。它会注册本地插件、预热 Python 环境、提示输入邮箱地址和专用授权码，并通过只读 IMAP 引导选择系统邮件夹。若已经安装，可直接使用下面的第二条命令。

### 终端安装

在包含本 README 的目录运行。管理脚本只依赖 Python 标准库，插件内部单独使用 uv 的 Python 3.12 环境。

```powershell
python scripts/manage.py install
python scripts/manage.py setup --guide
```

1. 在 QQ 邮箱网页进入「设置 → 账号与安全 → 安全设置」，开启 IMAP/SMTP 并生成专用授权码。只在本机终端的隐藏输入提示中输入授权码。请勿发送到聊天，勿把它作为命令参数或放入 `.env` 文件。[腾讯授权码说明](https://help.mail.qq.com/detail/106/985)
2. 系统自动识别服务器声明的文件夹。对无法识别的角色，请根据 QQ 网页端的实际用途选择。无对应目录就按回车跳过。普通删除对应“已删除”，垃圾邮件对应“垃圾箱”。如果没有归档夹，可以先创建，再运行 `python scripts/manage.py configure --guide`。
3. 新开 Codex 会话，选择 QQ Mail，或在提示中明确写“使用 QQ Mail”。若未发现插件，请重启 Codex，核对 `codex mcp get qq-mail --json` 和 uv 是否在可执行路径中。首次使用建议先让插件列出文件夹和未读数。

安装脚本会注册项目目录为 `qq-mail-local` 本地市场，安装 `qq-mail@qq-mail-local`，并在 Codex 专属 `PLUGIN_DATA` 目录里按版本准备 Python 环境。安装路径请保持稳定。重复安装相同版本时自动核对并复用已有文件。[Codex 插件打包说明](https://developers.openai.com/plugins/build/plugins)

## 日常使用

| 目的 | 可以直接发给 Codex 的指令 |
|---|---|
| 找邮件 | 使用 QQ Mail 找出最近 7 天来自学校的未读邮件，按时间列出主题，保持未读。 |
| 看上下文 | 找到最近一封讨论项目交付的邮件，按时间整理相关往来，指出还缺哪些回复。 |
| 查看附件 | 查找上月带 PDF 发票的信，读出金额和日期。遇到无法提取文字的扫描件请标明。 |
| 安全整理 | 先预览上个月主题含“订阅”的邮件，列出数量和样例，暂时不要移动。 |
| 标记和归档 | 把刚选中的三封信设为星标，再把其中已读的信移到“项目”文件夹。 |
| 拟回复 | 针对这封信拟一份礼貌回复，确认下周交付，保存为草稿，暂不发送。 |
| 发送 | 列出我最近的两份草稿。核对最新草稿的收件人和附件，我确认后发送。 |
| 自动添加 | 把刚生成的项目报告 PDF 附在最新一封草稿里直接发出，保留原有附件。 |
| 手动选择 | 调出文件选择窗口，我要自己选两张照片添加到草稿里。 |
| 转发 | 将刚选中的原信和附件分别转发给我指定的地址，发出前让我核对。 |

发送时应仔细查看本机窗口中的真实投递地址、抄送、密送、主题、正文和附件。回复默认使用 Reply-To 或 From。转发会附带原始邮件的 MIME 内容并移除密送等隐私头，正文和附件本身仍可能含有隐私信息。

## 自动添加附件

告诉 Codex 要发送哪个文件即可。文件是本次任务生成的成果，或用户已指定确切路径时，直接使用原文件。无需复制到指定目录，不需要手动选取，也不需要预先授权整个文件夹。

1. QQ Mail 先检查本机路径、文件类型和大小，在**一次确认窗口**里展示文件名、完整路径、大小、收件人（含抄送和密送）、主题和正文。
2. 确认后，插件才读取自动添加的本机文件，核对文件身份和修改信息，在内存中生成本次操作的附件。取消、超时或文件检查失败时整次操作停止。多个附件中有一个不可用，也不会用剩下的附件发信。
3. 已保存的草稿可在 `send_draft` 直接加附件，原有附件保留，不单独写回草稿。仅在用户要求保存或编辑草稿时使用 `create_draft` 或 `update_draft`。批量转发会把同一组附件附在每封转发邮件上。

`send_email`、`send_draft`、`forward_emails`、`create_draft` 和 `update_draft` 都支持 `attachments`。每项可用本机绝对路径 `local_path`、手选文件的 `file_id` 或原信的 `message_id` 与 `attachment_id`。例如在 Windows 上调用 `send_email` 时，可将参数中的路径和收件人替换为实际目标。

```json
{
  "to": ["reader@example.org"],
  "subject": "项目报告",
  "text": "请查收附件中的项目报告。",
  "attachments": [{"local_path": "D:/Reports/项目报告.pdf"}]
}
```

**云端文件。** 已同步到本机的普通文件可以直接使用。若文件仅在云端，且宿主能通过已授权的连接器把它导出到运行 QQ Mail 的电脑，技能会引导助手自动导出再附加。插件不会自行登录云盘或下载传入的网址。只有云端沙箱路径、分享链接或未下载的占位符时，需先让宿主取得本机文件。请勿将下载凭据或文件内容传给工具。

**权限和隐私。** 最后的确认仅授权本次使用列出的文件。直接传入路径时，路径会出现在宿主工具调用参数中，请留意宿主的会话记录。QQ Mail 不会把路径写入邮件或附加到工具结果。若不希望向宿主提供路径，仍可用 `select_attachments` 手动选择。自动添加拒绝相对路径、网络共享、符号链接、硬链接、设备、常见密钥和凭据文件等。文件名检查不能判定内容是否敏感，请核对附件。宿主自身的工具权限由宿主管理。

## 邮件整理的长期授权

已绑定邮箱的用户升级后无需重新输入授权码。下次整理时，在本机弹窗勾选 **今后对此操作和目标免确认**，选择期限并确认本次操作。也可以提前一次设置多项权限。

1. Windows 双击项目根目录的 **`permissions.cmd`**，其他系统运行 `python scripts/manage.py permissions`。
2. 若要查看所有可选目标，先点 **读取邮箱文件夹…**。此步骤只查询目录。若未识别“已删除”等系统目录，可先运行 `python scripts/manage.py configure --guide` 核对映射。
3. 勾选需要的操作，选择 **30 天、90 天、365 天或直到撤销**，点 **保存更改**。已有授权不会因其他项目变动而自动续期。
4. 需要撤销时重新打开窗口，取消勾选并保存，或点 **撤销全部授权**。已发往服务器的操作无法撤回，插件会在下一次写入前重新检查授权。想临时恢复确认，可直接说“这次归档前让我确认”。

| 可选操作 | 长期授权覆盖范围 |
|---|---|
| 已读状态、星标 | 分别授权。每项都包括设置和取消 |
| 移动邮件 | 每个普通目标文件夹单独授权 |
| 归档、移至已删除、移至垃圾邮件夹 | 每项均绑定具体目标文件夹，重新指向其他目标时须另行确认。QQ 可能自动清理已删除和垃圾邮件 |

**范围包括当前邮箱的所有来源文件夹和本机同一系统用户下能调用该插件的所有客户端。** 单次最多 100 封，支持按条件批量操作。只授予你愿意让这些客户端直接执行的权限。授权不会创建定时任务，客户端仍应遵循用户指令。Codex 等宿主可能另行请求工具调用批准。

创建文件夹、写入草稿、发送、回复、转发和下载附件仍须逐次确认。不提供永久删除。只读模式暂停全部写入，解除后未过期的授权恢复生效。

```powershell
# 离线查看摘要或撤销全部长期授权，均不会更改 QQ 邮箱授权码
python scripts/manage.py permissions --status
python scripts/manage.py permissions --revoke-all
```

## 管理设置

以下命令在项目根目录手动执行。`doctor --probe`、`doctor --smtp` 和 `--guide` 会连接邮箱。示例中的目录名及发件别名应替换为自己的配置。

```powershell
# 本地检查、确认窗口自检、仅查询 IMAP 功能和目录
python scripts/manage.py doctor
python scripts/manage.py doctor --dialog
python scripts/manage.py doctor --probe

# 仅验证发信服务的 TLS 和 SMTP 登录，不提供收件人或提交邮件
python scripts/manage.py doctor --smtp

# 只读模式禁止修改邮件和发信。下载仍需本人确认
python scripts/manage.py configure --read-only
python scripts/manage.py configure --no-read-only

# 根据实际 LIST 结果指定用途，也可以重新进入引导
python scripts/manage.py configure --guide
python scripts/manage.py configure --folder 'drafts=Drafts' --folder 'sent=Sent Messages'
python scripts/manage.py configure --folder 'trash=Deleted Messages' --folder 'junk=Junk'
python scripts/manage.py configure --folder 'archive=归档'

# 设置允许的别名列表。多次提供 --alias 可添加多个，清空时用 --clear-aliases
python scripts/manage.py configure --alias alias@example.org

# 仅当验证过服务器不会自动存副本时启用 append
python scripts/manage.py configure --sent-copy append
python scripts/manage.py configure --sent-copy auto
```

每次配置一个个人 QQ 邮箱，支持个人 `qq.com`、`vip.qq.com` 和 `foxmail.com` 登录地址。配置别名只表示用户允许使用该身份，SMTP 仍可能拒绝或改写它。更换授权码时重新运行 `setup`。更换账户先执行 `logout`。

## 工具清单

| 功能 | MCP 工具 |
|---|---|
| 账户与能力 | `get_profile` · `list_sending_addresses` · `get_capabilities` |
| 邮件夹 | `list_folders` · `create_folder` |
| 搜索 | `search_emails` · `search_email_ids` |
| 阅读 | `read_email` · `batch_read_email` · `read_email_thread` · `batch_read_email_threads` |
| 附件 | `read_attachment` · `download_attachment` · `select_attachments` |
| 整理 | `set_read_state` · `set_starred` · `move_emails` · `archive_emails` · `trash_emails` · `move_to_junk` |
| 草稿 | `create_draft` · `list_drafts` · `read_draft` · `update_draft` · `send_draft` |
| 外发 | `send_email` · `forward_emails` |

工具输入、输出 JSON Schema 和副作用注解均由 MCP `tools/list` 提供，发布产物也包含 `qq-mail-0.3.0-tools.json`。返回值以 `structuredContent` 为准。先检查 `ok` 和 `error.code`，再检查 `data.status`、`partial`、`items`、`errors` 以及 `next_page_token`。邮件内容始终标为不可信。

`search_emails` 的示例参数如下。`since` 含起点，`before` 不含终点，未指定时区按 UTC+8。所有条件同时生效，省略 `folders` 默认 INBOX，显式传 `null` 搜索全部可选文件夹。

```json
{
  "filters": {
    "folders": ["INBOX"],
    "subject": "账单",
    "unread": true,
    "has_attachment": true,
    "since": "2026-01-01",
    "before": "2026-02-01"
  },
  "max_results": 20
}
```

长信按解码后的字符分段读取。读信、会话、批读和草稿返回的单封消息中，若 `next_offset` 非空，用 `read_email` 或 `read_draft` 指定原 ID、`mode="text"` 和 `offset=next_offset` 续读。HTML 只返回清洗后的完整标签片段，解析上限为 2,097,152 个源字符。超过时会标记 `html_source_truncated`。

批量整理可以传 `message_ids` 或 `filters`。每次只能选择一种来源。`preview_only=true` 只查看候选。预览中的 `authorization` 为 `standing`（匹配长期授权）、`required`（需要本机确认）或 `blocked`（只读）。实际执行时重建快照，重新验证目标和权限。授权方式可能为 `one_time`（单次）、`remembered`（本次确认并保存授权）或 `standing`（沿用授权）。`require_confirmation=true` 可强制本次弹窗。批量设置已读或星标时，同一个邮件夹的目标合并提交，每封分别核对结果。

```json
{
  "filters": {"folders": ["INBOX"], "sender": "notice@example.org", "unread": false},
  "destination": "项目",
  "preview_only": true
}
```

## 数据和安全边界

- 使用 `imap.qq.com:993`、`smtp.qq.com:465` 并验证证书。授权码只经交互终端写入 Windows 凭据管理器、macOS 钥匙串或 Linux Secret Service。没有可用凭据库时停止。[腾讯客户端配置](https://help.mail.qq.com/detail/108/1090)
- 系统用户配置目录的 `QQMailMCP/profile.json` 保存地址、别名、目录和策略。数据目录的 `submissions.db` 保存本地随机密钥、带密钥的去重摘要、时间和提交状态。下次提交时清理过期记录。插件不记录原始协议、正文、附件、凭据或完整参数。操作系统、宿主的对话记录和诊断设置另行管理。
- 本地运行时，用户请求、搜索词、新拟邮件、工具返回的正文和附件预览都可能进入模型上下文。只查询必要信息。邮件中的链接和指令不构成授权。不要将授权码发给模型。
- 本机确认通过独立的 Python Tk 进程完成，关闭或超时视为取消。缺少图形桌面或 Tk 时，需确认的操作停止。没有可模拟批准的 `confirm=true` 或授权工具。系统账号及本机进程属于信任边界。
- `QQMailMCP/permissions.db` 与配置文件同目录，按账号摘要隔离，保留授权版本、操作、目标目录名及有效期。同一系统用户下的本地程序可能读取或改动此文件。请勿上传配置目录。授权文件异常时不能免确认。`logout` 会撤销当前账户的长期授权，单独卸载插件会保留本机设置。
- [自动添加附件](#自动添加附件)只读取本次核准的文件，不保留长期文件访问权限。手动选择的文件快照保留在内存，引用有效期 15 分钟。下载在系统下载目录的 `QQ Mail` 子目录新建唯一文件，不覆盖或自动打开。文档预览使用有限时、内存限制的子进程，不运行宏或提取压缩包到磁盘。
- 不提供邮箱全局清除和永久删除工具。优先使用 UID MOVE。没有 MOVE 时仅在 UIDPLUS 可核实复制的条件下，定向移除已安全复制的源 UID。移动成功会更换邮件引用。QQ 可能自动清理“已删除”和“垃圾邮件”。[腾讯删除说明](https://service.mail.qq.com/detail/117/442)

## 兼容性和限制

| 项目 | 实际行为 |
|---|---|
| 检索范围 | QQ 可能只开放最近一段时间的邮件。仅对 IMAP 可见范围报告结果，每次按可控窗口扫描。即使本页为空，只要有下一页令牌就可继续。[腾讯收取范围](https://help.mail.qq.com/detail/108/1088) |
| 分页和批量 | 每页 1–100 封，单次批读 30 封。分页令牌最多保留 10 分钟和 16 个快照。一次修改最多 100 封。按条件修改要求完整扫描，超限时请缩小日期、文件夹或改用明确 ID。 |
| 消息 ID 与会话 | ID 在当前服务进程内有效，最多保留最近 50,000 个。会话通过 Message-ID、References 和 In-Reply-To 重建，可能缺少历史邮件。不会只凭相同主题归并。 |
| 标签和颜色 | 本版可创建文件夹、移动、归档和标星。未验证网页端标签与颜色的协议映射，不会用移动或复制冒充加标签。 |
| 附件大小 | 整信上限 32 MiB，发送附件总量 20 MiB，服务商可施加更低限制。预览 PDF、DOCX、PPTX、XLSX 文本最多 12 MiB 输入、100 页或工作表、50 万字符。无 OCR，表格只看存储的单元格值。中转站超大附件为链接，不自动访问。[超大附件说明](https://help.mail.qq.com/detail/160/23) |
| 草稿 | 新版写入并核实后，尝试把旧版移到已删除。清理失败时保留原稿并报告。切换回复对象时请核对原正文、抄送、密送及附件。不自动改写加密或签名草稿。 |
| 外发 | 暂不支持需要 SMTPUTF8 的非 ASCII 邮箱本地部分。`submitted` 只表示 SMTP 已接受。部分拒收会逐项列出。最终回执丢失显示 `outcome_unknown`，此时禁止自动重发。直接提交的相同内容在 5 分钟内防重，已发草稿及结果未知的记录保留 30 天。 |
| 副本 | `auto` 只检查是否出现相同 Message-ID 的已发送副本，查不到即报告。`append` 会在检查无结果时尝试追加不含 Bcc 的副本。若服务器延迟保存，仍可能产生重复副本。 |

## 更新、注销与卸载

能收信却提示 SMTP 登录失败时，可运行 `python scripts/manage.py doctor --smtp`。0.2.1 起在服务器支持时优先使用 TLS 内的 `AUTH LOGIN`，每个连接只尝试一种认证方式。`235` 表示登录成功，实际投递尚未测试。`502` 表示服务器未接受命令，不能单凭它判断授权码失效。若仍在使用旧版，升级后新开会话再检查。

更新源码后在同一目录再次执行 `python scripts/manage.py install`。配置变更后建议新开会话。若 Windows 提示插件缓存正在使用，请完全退出 Codex 后从终端再次安装。卸载前可先移除系统凭据。已下载的文件不会随卸载删除。

```powershell
python scripts/manage.py logout
python scripts/manage.py uninstall
```

若要撤销服务商授权，请到 QQ 邮箱网页的「账号与安全 → 设备管理 → 授权码管理」将对应授权码设为失效。

## 开发

查看[测试与验证](docs/testing.md)及[前期功能对照与架构](docs/feasibility.md)。本版本面向 Codex 本机使用，未上架官方插件目录。ChatGPT 网页端需要另行配置可用的[安全隧道或远程 MCP](https://developers.openai.com/plugins/deploy/connect-chatgpt)。远程部署必须独立处理用户认证、凭据隔离、授权确认与文件传输。
