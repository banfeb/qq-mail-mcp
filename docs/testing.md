# 开发与验收

## 离线自动测试

在仓库根目录下用 PowerShell 执行。安装依赖需要访问包源，自动化测试仅使用生成的数据和模拟服务。

```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path (Get-Location) '.venv'
$env:PYTHONUTF8 = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
uv sync --project plugins/qq-mail --frozen --python 3.12
.\.venv\Scripts\python.exe -m pytest -q tests
.\.venv\Scripts\ruff.exe check --config plugins/qq-mail/pyproject.toml plugins/qq-mail/src tests scripts
.\.venv\Scripts\ruff.exe format --check --config plugins/qq-mail/pyproject.toml plugins/qq-mail/src tests scripts
.\.venv\Scripts\python.exe scripts/package.py
```

其他平台可参考仓库内的 [CI 配置](../.github/workflows/tests.yml)。测试覆盖的层次如下。

| 范围 | 重点验证 |
|---|---|
| IMAP 和 SMTP | 使用 IMAPClient 和 smtplib 解析模拟协议响应。验证 TLS 参数、中文文件夹、UIDVALIDITY、BODY.PEEK、BODYSTRUCTURE、MOVE、UIDPLUS、APPEND、收件人拒绝及最终响应丢失。覆盖服务器同时声明 LOGIN 与 PLAIN、只提供 PLAIN、登录被拒绝后停止以及诊断时不发送信封和正文。 |
| MIME 与文档 | 中文编码、嵌套结构、重复文件名、CID 图片、HTML 清洗、签名草稿、密送剥离、回复全部和 EML 转发。PDF 及 Office 预览覆盖异常文档和解压限制。 |
| 查询 | 时区边界、关键词、标记、附件、跨夹分页、超出预算、游标失效、引用图缺失与循环。 |
| 写入 | 确认取消和超时、预览后新增或变更、账户切换、按文件夹合并 UID STORE、部分失败、丢失的 UID、草稿替换与副本、重复提交抑制。 |
| 长期授权 | `test_permissions_store.py`、`test_dialog_controls.py`、`test_standing_consent.py` 验证默认关闭、六种操作、精确目标、角色变动、跨会话、过期、强制确认、撤销、并发变更、只读、异常存储和外发隔离。STDIO 测试还验证伪造授权参数被拒绝。 |
| 本机安全 | 凭据库故障、不可隐藏输入、路径约束、不可变的附件快照、删除与垃圾邮件分离、含恶意指令的信件、参数和错误脱敏。 |
| 自动附件 | `test_local_paths.py` 检查本机路径、链接、设备、凭据文件、大小和文件替换。`test_auto_attachments.py` 验证确认前不读取本机内容、五种工具的单窗口核准、混合来源顺序、MIME 往返、草稿和转发、取消及账户变更。`test_dialog_controls.py` 检查本机附件栏与实际投递地址。 |
| 端到端 | `tests/test_stdio.py` 启动独立进程，使用真正的 MCP 客户端初始化、发现工具、校验 JSON Schema、调用所有工具。只在测试入口注入内存邮箱和模拟确认器，插件包没有测试授权开关。 |
| 安装 | 核对 Codex 返回的插件路径和已安装文件，验证重复安装复用缓存、更新替换、未启用配置及来源不一致时的处理。 |

某些 Windows 沙箱阻止 asyncio 创建本机 socketpair，表现为事件循环初始化停滞。需在允许本机进程通信的环境运行 STDIO 测试。测试无需向 QQ 服务器发送请求。

## 安装验证

`scripts/manage.py install` 会修改当前 Codex 配置。如需隔离验证，在独立终端将 `CODEX_HOME` 指到新的测试目录。不要将临时环境变量设置成系统全局变量。

```powershell
$env:CODEX_HOME = Join-Path (Get-Location) '.qa/codex'
New-Item -ItemType Directory -Path $env:CODEX_HOME -Force | Out-Null
python scripts/manage.py install
.\.venv\Scripts\python.exe scripts/smoke.py
python scripts/manage.py uninstall
```

`scripts/smoke.py` 使用 `codex mcp get qq-mail --json` 提供的真实启动命令、环境和工作目录，强制 uv 离线，验证握手、工具列表和一条无效参数调用，不读取邮箱。该环境下无需执行 `setup`。`CODEX_HOME` 不隔离操作系统的凭据库或用户邮箱设置。

## 已验证的服务边界

开发期间在 Windows 上完成了本地 Codex 安装、STDIO 启动和模拟邮箱端到端测试。另对腾讯公开端点完成无账号的加密握手。IMAP 993 与 SMTP 465 都协商到 TLS 1.3，IMAP 登录前声明了 MOVE 和 UIDPLUS，SMTP EHLO 返回 250。未提交身份信息、收件人或邮件正文。登录后的权限、目录映射、写入行为及投递情况仍需对应账户验收。

Windows 正在运行的旧版会话可能持有缓存目录。发布新版时应同时更新 `plugin.json`、`pyproject.toml`、`src/qqmail/__init__.py` 和 `mcp.json` 内的环境目录版本，再运行 `uv lock --project plugins/qq-mail`。打包脚本会核对这些版本。使用按版本隔离的环境可以在不打断旧会话的情况下安装新版本。

## 可选实账验收

建议准备专用测试邮箱、两个可控收件地址、仅包含合成数据的文档和独立测试文件夹。每一步均应由用户在本机操作，账号绑定与签发授权码不应交给模型。

1. 初始绑定时加 `--read-only --guide`，检查 `doctor --probe` 返回的目录及协议扩展。确认 QQ 邮箱网页端设置的历史收取范围。
   - 发信服务可单独运行 `python scripts/manage.py doctor --smtp`。只验证登录，返回 `authenticated`、`method` 和数字状态码。默认 `doctor` 和仅 IMAP 的 `--probe` 都不会触发 SMTP 登录。
2. 在网页端记下测试信的未读、星标与附件内容。搜索、分页、长信续读、读取会话和下载后再核对。预期未读标志保持不变。
3. 关闭只读模式。先取消一次写入确认，核实未发生变化。再测试新建、移动、已读、未读、星标、按条件归档和普通删除。检查相邻邮件不受影响。
   - 可选的长期授权验收仅用专用测试账户。通过 `permissions.cmd` 为一个测试文件夹授权，确认重开会话后移动到它无需插件弹窗，移往其他目标仍要求确认。使用 `require_confirmation=true` 临时恢复弹窗。撤销授权后在原会话预览同一操作，应返回 `required`。
4. 建立带 HTML、密送和附件的回复草稿，分别用网页端、插件查看。更新一项并验证其余字段，确认新版可继续编辑。验证客户端并发编辑不会被旧版本覆盖。
   - 将本次生成的合成文件作为 `local_path` 直接传入。核对只有一个本机窗口，逐项展示名称、大小、完整路径和邮件内容。先取消并验证草稿未更改。再确认保存并核对附件字节及文件名。云盘场景仅用宿主有权导出的合成文件，确认工具参数里没有下载令牌、网址或原始数据。
5. 仅在明确批准后，向可控地址发送测试邮件。检查回复链、附件字节、密送隐私、草稿清理和已发送副本。如果 QQ 会自动保存副本，保持 `sent_copy=auto`。出现 `outcome_unknown` 先核对实际收件和已发送记录，禁止自动重发。
6. 完成后执行 `logout`，并在 QQ 邮箱管理页面撤销专用授权码。只记录功能是否通过及脱敏错误码，勿提交真实邮件、账户信息、日志或抓包。
