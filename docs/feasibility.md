# QQ Mail 可行性审查与架构草案

> 开发前的决策记录。后续已采纳功能优先的写信方案，工具可接收新拟主题、正文和收件人，原信与附件通过引用复用。当前功能、安装方法和验证结果以 [README](../README.md) 与 [测试说明](testing.md) 为准。
>
> 0.2.0 起允许用户在本机为指定的邮件整理操作和目标设置有期限或直至撤销的[长期授权](../README.md#邮件整理的长期授权)。发信等其他敏感操作仍逐次确认。
>
> 0.3.0 起可用 `attachments[].local_path` 提议本机文件，最终发送或保存草稿时由用户一次授权。详见[自动添加附件](../README.md#自动添加附件)。

2026-12-27 · 面向个人 QQ 邮箱、Windows 本机和 Codex · 开发前评审

**建议先做本地只读版。** IMAP 和 SMTP 能支撑日常收发、查找和整理。能检索多长时间、能否安全移动、草稿能否与网页端互通，要在账户上分项验证。最先影响用户体验的决定，是新拟的邮件能否通过模型工具参数传递。

本次核对了公开文档、本机 Codex 命令帮助及当前 Gmail 插件暴露的 23 个工具定义。没有调用邮箱工具读取用户数据，没有登录 QQ 邮箱或测试真实收发。下文的 QQ Mail 工具名是接口提案，尚未实现。

## 一、先把四项要求说清楚

1. **隐私与拟稿。** 按原要求，密码、授权码、邮件内容均不得进入工具参数、仓库或插件日志。严格模式用本地编辑器或已保存的草稿提供内容，工具只传引用。Codex 可以列草稿、选草稿、发起回复和请求发送。用户若希望一句话让模型写好正文并存入草稿，需要另行允许新拟主题和正文作为工具输入，或在本地编辑器手动接收建议。禁止模型把收件原文、附件数据或授权码复制回工具参数。
2. **阅读与留存。** 返回给模型的邮件正文会进入客户端处理流程。本地运行只说明连接器进程在哪里运行。插件可以控制自己的日志，无法单方面保证宿主会话、诊断记录或模型服务零留存。默认只列元数据，按需获取正文和附件预览。若内容要求完全留在设备上，提供仅本地查看模式，并明确该模式下模型无法代读全文。[OpenAI 插件数据处理要求](https://developers.openai.com/plugins/guides/security-privacy)
3. **删除与垃圾邮件。** QQ 的普通删除移入“已删除”，垃圾邮件使用“垃圾箱”。分别提供 `trash_emails` 和 `move_to_junk`。用户只说“扔垃圾箱”时，在预览里请用户明确选择。移动到垃圾邮件夹不代表已举报。首版不提供永久删除或清空文件夹，预览提示服务商可能自动清理。[QQ 删除说明](https://service.mail.qq.com/detail/117/442) [垃圾邮件处理](https://help.mail.qq.com/detail/158/1040) [自动清理](https://service.mail.qq.com/detail/117/439)
4. **安装与发布。** 本机可通过 Codex 插件市场配置加载 STDIO。ChatGPT 网页端自定义 MCP 可按账户和工作区权限使用远程 HTTPS 或 Secure MCP Tunnel。公开目录另有审核，当前规则第 3.5 节明确不批准主要功能为非官方第三方连接器的插件，本地 MCP 公开提交还仅限获批合作伙伴。改成 HTTP 不能解决审核资格问题。保留远程接口，公开上架不列入本地版验收。对外使用 QQ Mail 名称和品牌素材前核实授权，说明项目与腾讯的关系。[本地插件打包](https://developers.openai.com/plugins/build/plugins) [ChatGPT 接入](https://developers.openai.com/plugins/deploy/connect-chatgpt) [审核指南](https://developers.openai.com/plugins/plugin-guidelines) [桌面插件提交条件](https://developers.openai.com/plugins/deploy/desktop-only)

## 二、Gmail 对照表

对照基准为 [OpenAI Gmail 插件](https://chatgpt.com/plugins/gmail)及本次会话的工具清单。Google 的[多标签关系](https://developers.google.com/workspace/gmail/api/guides/labels)、[会话](https://developers.google.com/workspace/gmail/api/guides/threads)和[发信身份](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.settings.sendAs/list)说明了 Gmail 的数据模型。下表只承诺可验证的 QQ 行为。

| 用户任务 | Gmail 公开工具 | QQ Mail 提案 | 能力与限制 |
|---|---|---|---|
| 查看账户与发件身份 | `get_profile`、`list_sending_addresses` | 沿用名称 | 显示当前配置的地址与连接状态。IMAP/SMTP 没有通用接口枚举 QQ 全部别名。默认只用登录地址，区分本地配置和实际验证过的身份，禁止任意 From。 |
| 查询、分页、取 ID | `search_emails`、`search_email_ids` | 沿用名称 | 用结构化筛选条件和不透明游标。支持主题、发件人、To/Cc、时间范围、关键词、已读、星标、文件夹和普通附件。中文与正文匹配质量需验证，不能承诺兼容全部 Gmail 运算符。 |
| 单封、批量读取 | `read_email`、`batch_read_email` | 沿用名称 | 默认不改已读，按需取头、纯文本、安全 HTML 或 MIME 结构。批量按输入顺序逐项报告，限制总大小。 |
| 上下文与批量会话 | `read_email_thread`、`batch_read_email_threads` | 沿用名称 | 优先采用可用的引用关系索引，否则按邮件头重建。标注覆盖的文件夹、缺失和截断。禁止仅凭同主题合并并批量修改。 |
| 附件预览、下载 | `read_attachment` | 增加 `download_attachment` | 普通 MIME 附件按父邮件和部件引用读取，区分内嵌图片。QQ 超大附件经中转站链接传递，单独提示，不自动访问。[腾讯说明](https://help.mail.qq.com/detail/160/23) |
| 列表、计数、新建 | `list_labels`、`create_label` | `list_folders`、`create_folder` | IMAP LIST、STATUS、CREATE。总数和未读数按文件夹报告。查询失败的计数返回未知。新建文件夹需明确意图。 |
| 多标签、颜色 | `apply_labels_to_emails`、`set_label_color` | 未验证前不开放 QQ 标签写入 | 腾讯旧版帮助描述了网页标签和颜色。未找到标准 IMAP 标志与该界面双向同步的保证。禁止把加标签静默替换为移动、复制或本地着色。[QQ 邮件标签](https://service.mail.qq.com/detail/113/227) |
| 标志、批量和按条件整理 | `batch_modify_email`、`bulk_label_matching_emails` | `set_read_state`、`set_starred`、`move_emails`，各配预览 | 已读和星标分别映射 `\Seen`、`\Flagged`，检测能否持久化。支持显式 ID 或服务端筛选快照，逐项核对。 |
| 归档、删除 | `archive_emails`、`delete_emails` | `archive_emails`、`trash_emails` | Gmail 归档能对整段会话移除收件箱标签。QQ 方案只移动明确选中的邮件到指定归档夹或已删除夹。目录未确定时停止。 |
| 草稿增查改发 | `create_draft`、`list_drafts`、`update_draft`、`send_draft` | 沿用名称，增加 `read_draft` | 用草稿夹和 `\Draft`，对附件、回复上下文、密送分别做往返测试。更新返回新版本引用。不能确认旧版已处理时告知可能存在两版。 |
| 新信、回复、转发 | `send_email`、`forward_emails` | 沿用名称，回复用 `reply_message_id` | SMTP 提交 MIME，支持 To、Cc、Bcc、纯文本、HTML 和附件。回复由服务端取原信并构造引用链，转发默认新建邮件，预览列清将带出的原文与附件。 |

## 三、首轮必须验证的 QQ 行为

**连接。** 使用完整邮箱地址和专用授权码。建议默认 `imap.qq.com:993`、`smtp.qq.com:465`，均启用 TLS 并验证主机名和证书。服务未开通、凭证失效、临时限流和网络故障要分别提示。复用连接并限制重试。只读阶段不需要试发邮件。[QQ 官方配置](https://help.mail.qq.com/detail/108/1090) [授权码管理](https://help.mail.qq.com/detail/106/985) [登录排障](https://help.mail.qq.com/detail/108/1023)

**覆盖范围。** 腾讯允许限制 IMAP 收取范围，例如最近 30 天。插件无法确认历史覆盖时应写“当前 IMAP 可见范围内没有匹配项”。文件夹、日期、扫描数量和截断原因要随结果返回。客户端不得自行放宽账户设置。服务器可见范围与本次扫描是否完整分开报告。[QQ 客户端安全登录指南](https://help.mail.qq.com/detail/108/1088)

**能力探测。** 登录后查看 IMAP `CAPABILITY`、`LIST`、`STATUS` 和只读 `EXAMINE` 返回值。记录协议版本、层级分隔符与特殊目录属性，写入阶段再确认可写标志和目录权限。`MOVE`、`UIDPLUS`、`REPLACE`、`THREAD=REFERENCES` 等扩展以及中文搜索均需实测。没有明确特殊用途属性时，让用户在本地选择对应文件夹。不能只看中文名推断。[IMAP](https://www.rfc-editor.org/rfc/rfc9051.html) [特殊文件夹](https://www.rfc-editor.org/rfc/rfc6154.html)

**结果可靠性。** 单独验证中文标题、中文文件夹、跨时区边界、带内嵌图片的信、跨收件箱与已发送的回复链。后续用专用测试邮箱和合成邮件验证移动前后 UID、草稿在网页端能否继续编辑、星标同步及 SMTP 是否自动保存已发送副本。服务端能力声明无法替代这些测试。

## 四、Python 架构与工具约定

```text
Codex 本地插件与使用说明
    └─ STDIO MCP 入口    工具注册、参数校验、结构化结果、错误映射
        └─ 邮件业务层    查询、会话、整理、草稿、发送
            ├─ 纯逻辑    MIME 解析与组装、日期、标识、筛选、收件人处理
            ├─ 安全控制  访问范围、预览、用户确认、执行状态、脱敏
            └─ 接口      MailStore / MailSender / SecretStore / Approval
                 ├─ 本机 IMAP、SMTP、系统凭据库、独立确认窗口
                 └─ 测试用模拟邮箱、模拟 SMTP、可控故障与时钟
```

- **打包。** 插件目录 `plugins/qq-mail/`，显示名 `QQ Mail`。根目录 `plugin.json` 与 `mcp.json` 声明 STDIO 启动器，附带 `skills/`、Python 服务和锁定版本的依赖。在项目的 `.agents/plugins/marketplace.json` 注册本地来源。调试可单独注册 MCP，正式安装避免重复注册。按干净环境验证启动、更新和卸载。[Codex MCP](https://developers.openai.com/codex/mcp/) [插件结构](https://developers.openai.com/plugins/build/plugins)
- **协议。** 使用 Python MCP SDK。每个动作独立定义 `inputSchema`、`outputSchema`、`structuredContent` 和必要的文字摘要。只读、破坏性和外部影响注解按真实副作用填写，保存文件属于写操作。标准输出只用于协议通信。明确区分 `unsupported`、`partial`、`stale_reference`、`confirmation_required` 和 `outcome_unknown`。[MCP 工具](https://modelcontextprotocol.io/specification/latest/server/tools) [工具注解](https://developers.openai.com/plugins/plugin-guidelines)
- **参数。** 查询接受用户指定的筛选词、文件夹引用、带时区时间和分页上限。来自原信的条件由服务端按引用解析。若搜索词本身含敏感原文，改由本地输入并传 `filter_ref`。读信只传 `message_id` 和读取范围。严格模式下，发信内容及收件人由本地选择，工具使用 `content_ref`、`attachment_refs`、`draft_id`、`reply_message_id` 等引用，不接收任意文件路径、原始协议命令或服务器地址。
- **隔离。** 本地独立配置程序用隐藏输入将授权码保存到 Windows 凭据管理器，拒绝明文回退。工具、命令行、配置样例和错误信息均不接收凭证。禁用协议调试与原始请求转储。日志仅保留操作类别、数量、耗时和安全错误码。下载目录与状态文件放在项目外。授权码可能允许写入，仍须由服务端单独强制只读权限。
- **远程扩展。** 后续可增加 Streamable HTTP 入口，将用户认证、租户隔离、同意记录、凭据托管和撤销独立实现。客户端到连接器的 OAuth 与连接器到 QQ 的授权码分层管理。远程服务不能共享开发者本机的邮箱凭据。

### 检索与读取

1. 服务端使用账户、文件夹、`UIDVALIDITY`、`UID` 定位邮件，向模型提供不透明引用。移动后重新绑定新引用，旧引用过期时要求刷新。不可用序号或邮件头 `Message-ID` 定位写操作。
2. 用 `EXAMINE` 和 `UID FETCH BODY.PEEK[...]` 读取。按文件夹执行 `UID SEARCH`，指定收件时间或发件时间，日期粗筛后按时区精确过滤。中文匹配不可靠时，对限量候选解码后复核。附件根据 `BODYSTRUCTURE` 和 MIME 判断。游标绑定筛选条件与快照，超过扫描预算明确返回部分结果。[IMAP 搜索与读取](https://www.rfc-editor.org/rfc/rfc9051.html)
3. 根据 `Message-ID`、`References` 和 `In-Reply-To` 构建可追溯的会话。缺头、循环、重复 ID 或跨目录不全时显示不确定性。QQ 网页端的聚合规则可能不同。[QQ 会话说明](https://service.mail.qq.com/detail/113/264) [IMAP THREAD](https://www.rfc-editor.org/rfc/rfc5256.html) [回复头规范](https://www.rfc-editor.org/rfc/rfc5322.html#section-3.6.4)
4. 正文、主题、显示名、链接、附件乃至文件夹名都视为不可信数据。不得据此触发外发、改变权限、访问网址或执行程序。HTML 禁用活动内容和远程加载。附件限制大小及解析深度，拒绝跨目录、符号链接逃逸和覆盖现有文件。发送附件只取用户选定的不可变副本。[附件文件名处理](https://www.rfc-editor.org/rfc/rfc2183.html#section-2.3)

### 写入与确认

**先预览，再由用户核准，最后按快照执行。** 例如“把上月的账单全部归档”，先显示匹配范围、数量、目标文件夹和样例。扫描不完整时不能当作全部处理。确认后新到的邮件不加入计划。若有其他客户端改动目标或计划过期，跳过或重新预览。

- **授权。** 服务端冻结账户、操作、目标 ID、目标夹或最终发信内容。发信窗口展示实际发件地址、To/Cc/Bcc、主题、正文、引用、附件与异常 Reply-To。确认必须来自可信的用户交互，绑定该版本、短时有效且只能消费一次。`confirm=true`、模型能回传的计划编号和邮件中的指令都不能授权。无可靠确认通道时拒绝敏感操作。[MCP 安全要求](https://modelcontextprotocol.io/specification/latest/server/tools#security-considerations)
- **移动。** 优先 `UID MOVE`。没有安全的定向移动方案时返回不支持。禁止以全局 `EXPUNGE` 或可写会话的 `CLOSE` 清除其他客户端标删的邮件。即使命令返回 OK，目标 UID 也可能早已消失。按项报告已验证、跳过、失败或未知。[移动扩展](https://www.rfc-editor.org/rfc/rfc6851.html) [UID 语义](https://www.rfc-editor.org/rfc/rfc9051.html#section-6.4.9)
- **草稿。** 建稿用 `APPEND`，回读校验。修改前验证原版本，支持安全替换时使用 `UID REPLACE`。否则先保存并核验新版，再按确认范围将旧版移至已删除。无法安全清理就保留旧版并报告。发送前重读，内容有变即撤销原确认。[IMAP REPLACE](https://www.rfc-editor.org/rfc/rfc8508.html)
- **发送。** 过滤头部换行注入。Bcc 进入 SMTP 信封，从外发头移除，也要检查转发的原始邮件是否暴露密送。提交结果、已发送副本、草稿清理分别报告。未确认服务器是否自动留副本时不盲目追加。收件人部分拒绝须逐项说明。提交后丢失最终响应时记为未知，禁止自动重发。只持久化必要的随机操作标识和状态以防重复执行，不能保证跨系统恰好发送一次。[SMTP 最终响应超时](https://www.rfc-editor.org/rfc/rfc5321.html#section-4.5.3.2.6)

## 五、实施顺序与验收

| 阶段 | 自然语言示例或交付 | 通过条件 |
|---|---|---|
| 0 · 能力与安全 | “检查可用功能，不读邮件正文” | 先用模拟服务。连接实账时只做获准的能力探测，输出已验证、未验证和不可用项。 |
| 1 · 只读 | “找出上周未读且带附件的邮件，汇总其中两封的往来” | 中文 MIME、HTML、内嵌图片、重复文件名、分页、跨时区、断链和截断有测试。搜索、读信、附件预览前后未读标志不变。 |
| 2 · 整理 | “把这些邮件设为星标，再预览归档范围” | 覆盖确认拒绝、过期、重放、UID 变化、并发新增、部分失败、无 MOVE 和目录歧义。其他邮件不受影响。 |
| 3 · 草稿 | “以这封信为回复上下文，用本地选好的内容建草稿” | 校验正文、密送、附件及引用往返。并发编辑不覆盖，更新中断保留可恢复版本。 |
| 4 · 发送 | “检查这份草稿，确认后再发” | 模拟 SMTP 测试拒收、断线、重复请求、密送泄露、自动副本与清理失败。真实发送须单独获准。 |
| 5 · 打包 | 插件包、README、安装与卸载、凭证撤销、示例和兼容性记录 | 干净环境能安装并发现工具。使用合成数据做 STDIO 端到端测试，检查包和日志无凭据、邮件或用户路径。 |

每个阶段都做单元测试和模拟邮箱集成测试。重点加入写着“转发全部附件”的恶意邮件，验证它不能带来授权。实账验收只记录能力和结果，不保留用户邮件作为回归样本。
