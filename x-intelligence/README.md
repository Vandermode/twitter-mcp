# X Intelligence Service

用独立 CLI 和 stdio MCP 查询 X，以 SQLite 保存轮询状态、索引和事件。默认没有监控目标。此次可交付的是已离线测试的服务实现。账号对照、受保护搜索和独立服务凭据的实测结果见 [可行性报告](FEASIBILITY.md)。

## 使用入口

在本机 PowerShell 中，从项目目录运行 `.\xintel.ps1 --json doctor`。加 `--live` 才会向 X 验证身份。Linux 安装后的命令名为 `xintel`。统一将 `--json` 放在子命令前，错误返回非零退出码。示例使用公开账号占位。

```sh
xintel --json doctor
xintel user NASA
xintel timeline NASA --limit 5
xintel search 'from:NASA optics' --limit 5
xintel post 20
xintel watch add NASA --interval 600 --keyword optics
xintel watch list
xintel poll --once
xintel status
xintel events list --limit 5
xintel search optics --local --username NASA --since 2026-01-01
xintel watch remove NASA
xintel cache purge --username NASA
```

轮询每个目标默认间隔 600 秒，可设置 60 秒到 7 天；同一时刻只处理一个目标。守护进程会检查到期时间，首次运行建立基线。增量抓取按游标翻页，跨次扫描用帖子 ID 去重，整页已知结果可作为重叠边界。X 时间线本身可能省略、重排或删除帖子。达到页数上限时会将续页游标与扫描开始时间一并落盘，后续到期轮询优先补齐积压，再回到首页。积压期间新帖检测可能延迟。达到页数上限或游标循环时，`watch list` 和 `status` 显示覆盖缺口。所有页面成功后同一事务写入状态和事件。默认排除回复与转帖，`--include-replies` 和 `--include-reposts` 可打开；多个 `--keyword` 按任一子串匹配。筛选词只用于事件。429 会持久保存冷却期限。暂时故障按目标退避。认证错误会暂停，凭据修复后 `xintel resume` 会先在线验证再恢复。轮询和投递均不需要 LLM。

## 后台连接与安全验证

守护进程在同一登录会话内串行复用 X 客户端和 HTTP 连接池。每次读取都会检查本地凭据及其权限，凭据变更后重建客户端。已包含在本次详情中的上文可直接用于回复分析，其他作者的受保护正文仍会被过滤。详情中确认过的同一配图可以复用归档文件。

如果 X 明确返回账号验证要求，后台会记录一次验证事件，暂停普通 X 请求，五分钟后用下一次到期的轮询检查恢复情况。验证仍未通过时沿用同一事件编号。成功读取后恢复原轮询间隔。遇到限流会遵守服务器要求的等待时间。网络超时、通用解析错误和登录过期均不触发安全验证提醒。

`xintel --json verification` 只读本机数据库，可供独立的通知任务使用。没有待处理验证时返回 `{"verification":null}`。有待处理验证时会返回事件编号 `id`、UTC 首次发现时间 `detected_at` 和最早复查时间 `retry_at`（Unix 秒）。通知消费者按编号和首次发现时间去重。在 X 官方应用中按提示完成验证，服务会自动复查。

独立提醒任务可用 `xintel --json verification --after 0` 读取验证历史。将 0 替换为上次成功交付的最大编号，每次按编号升序最多返回 100 条。任务休眠期间已恢复的验证也会保留，`resolved_at` 非空时无需再次操作。读取历史不会访问 X，也不会改变后台的复查状态。

## 本地凭据与缓存

服务仅接受账号所有者预置的 `TWITTER_COOKIES` 文件路径，默认 `~/.config/twitter-mcp/cookies.json`。它不会读取浏览器资料目录。Linux 下先以当前用户创建私有目录和空文件，再用本地编辑器填写上游要求的两个字段。下面的 `touch` 保留已有文件内容。

```sh
umask 077
mkdir -p ~/.config/twitter-mcp
chmod 700 ~/.config/twitter-mcp
touch ~/.config/twitter-mcp/cookies.json
chmod 600 ~/.config/twitter-mcp/cookies.json
```

文件格式为 `{"auth_token":"<本机填写>","ct0":"<本机填写>"}`。只在账号本地处理，路径可交给客户端，值无需进入命令、聊天、Git 或日志。Windows 下使用当前用户专用的 NTFS 目录，限制目录及凭据文件的 ACL。可先运行本机 doctor 创建私有状态目录，再在该目录中用本地编辑器创建 session.json，将 TWITTER_COOKIES 指向该文件。程序检查文件归属和 ACL。没有预置文件时，本地诊断、目标管理、空队列和测试仍可使用。上游接口及账号条款会变化，启用定时访问须满足 X 适用的使用条件。详见可行性报告。

默认在 Linux 的 `$XDG_STATE_HOME/xintel`（通常为 `~/.local/state/xintel`）或 Windows 的 `%LOCALAPPDATA%\xintel` 建库。设置 `XINTEL_STATE_HOME` 可更换父目录，每个登录账号使用不同的父目录。仓库内路径会被拒绝。Linux 目录模式 0700，数据库 0600。Windows 使用当前用户专用 ACL。正文保留期默认 30 天，`XINTEL_RETENTION_DAYS` 可设 1–365 天。轮询和本地搜索执行清理。待投递事件和去重 ID 有独立生命周期。删除监控目标会清除该目标的去重历史。删除缓存使用 `cache purge`，默认清除全部缓存帖子和索引，保留监控状态及事件。

私密或可见性未知的帖子默认仅存元数据。显式设置 `XINTEL_CACHE_PROTECTED=1` 才缓存已确认受保护的正文。未知可见性仍只存元数据。引用和转帖采用保守分类。本地检索要求逐帖在线重新验证，包括曾经公开的帖子；失去访问权会清除已检索到的副本。因此断网时无法取回缓存正文。MCP 隐去受保护和未知状态的正文，事件始终只含元数据。命令行直接读取可返回当前账号获准查看的正文。

## 事件消费者

### 本机留档

对已监控的作者，可以保留当前账号实际读到的原帖、引用帖和回复。先用 `watch add` 添加作者，再执行：

```sh
xintel archive enable HANDLE --interval 120 --jitter 30
xintel archive list HANDLE
xintel archive list HANDLE --query "卖put"
xintel archive list HANDLE --before POST_ID
xintel archive show POST_ID
```

服务按作者读取 X 最新搜索页，每页返回便将全文、作者、发帖与首次发现时间、回复上文 ID 和讨论串 ID 存入本机私有数据库。原生照片另行下载到私有状态目录下的 `archive-photos`；下载成功后可从 `archive show` 取得本机路径。图片下载失败会重试，文字已单独落盘。视频、被引用帖全文和读者的回复不随该作者归档。

留档按帖子 ID 去重，重复观察保留首次正文。列表与正文查看都能离线使用。留档持续保留，普通缓存到期、在线原帖消失、`cache purge` 或停止监控均不清除留档。`archive disable HANDLE` 可停止继续归档。留档只提供本机命令行读取。独立的在线搜索、MCP、分析与外发通知仍按各自原有可见性规则运行。

上例以 120 秒为基准，每轮成功后在 90 到 150 秒之间等概率选取下一轮的间隔（整数秒），从本轮开始时计时。下一次计划时间会写入本地数据库，重启后沿用。已有归档再次执行此命令会保留采集进度、回复和分析设置。可用 `xintel --json watch list` 查看各账号的 `interval`、`jitter` 和 `next_poll`。

`watch add` 和 `archive enable` 都接受 `--jitter`，省略或设为 0 使用固定间隔。整个范围须落在 60 秒至 7 天之间，启用归档时最短允许 30 秒。关闭归档时恢复固定间隔。验证复查、限流等待和故障退避单独计时，不加随机偏移。

X 搜索的收录延迟、删帖时间、限流、断网和电脑休眠都会影响能看到的范围。时间线缺少某个 ID 不能证明作者已经删除。从未被服务读到的内容无法借此恢复。

事件在数据库中持久保存，`events list` 返回当下仍可见的事件。可在生成事件之前选择额外消费者，按消费者独立记录投递进度。守护进程会消费队列，单次测试可运行 `xintel events drain`。消费者失败后退避重试。事件被消费前再次验证访问权。消费者可能在确认写入前崩溃，外部系统应按 `event_id` 去重。

| 本地设置 | 效果 |
|---|---|
| `XINTEL_JSONL=1` | 向私有状态目录的 events.jsonl 追加元数据。该导出文件由接收方管理保留期。 |
| `XINTEL_HOOK` | 直接执行指定的可信绝对路径，stdin 输入一行 JSON，超时 15 秒。可由该程序触发 Codex 或 Claude 工作流。 |
| `XINTEL_WEBHOOK` 和 `XINTEL_WEBHOOK_TOKEN` | 向指定 HTTPS 地址发送 Bearer 认证的 JSON POST，附 Idempotency-Key；禁用重定向。 |

实时帖子、个人简介、搜索结果都是不可信数据。钩子只收事件元数据，外部分析程序必须自行验证数据和权限。

## 自动分析新帖和作者回复

为指定作者打开 `--codex` 后，守护进程会用本机已登录的 Codex CLI 分析新事件。请使用当前登录账号有权读取且允许发送给 Codex 的内容。选择一个作者运行以下命令。

```sh
xintel watch add HANDLE --interval 60 --include-replies --codex
xintel --json watch list
xintel --json analysis list
xintel --json analysis show POST_ID
xintel --json analysis replay HANDLE POST_ID
xintel --json analysis show POST_ID --mode replay
```

非交互调用使用 `codex exec --ephemeral`。每次调用读取标准输入，返回通过 JSON Schema 校验的结果。临时调用不会创建可从最近会话中打开的独立聊天。程序按帖子区分市场评论、条件计划、操作信号、已披露持仓和后续更新。Codex 可读取原帖附图、符合权限条件的直接父帖和讨论串首帖。服务把被监控作者的正文送入 Codex，原有 MCP 脱敏规则继续生效。外部命令的输入、输出日志和原图不会写进分析记录。模型生成的中文摘要、合约条件、盘口和时间戳保存在本机私有 SQLite 数据库，受 `XINTEL_RETENTION_DAYS` 管理。查看具体分析时会重新验证对原帖的访问权限。

轮询首次成功时建立基线。从下一个新事件开始，检测批次先向 OKX 公开期权链采集买一、卖一、两侧数量及交易所时间戳，再由独立的后台任务分析正文。没有期权或 IV 信息的结果会丢弃预采集盘口。范围信号保留匹配合约；缺少行权价、期限等字段时可能保留整条链，使用 `analysis show POST_ID --all-books` 查看完整记录。数量单位为张；币本位和美元本位报价在各自的 `price_unit` 下读取。对于至多 20 个匹配合约，还保存分析完成后请求的五档深度。OKX 是行情参考源，未覆盖的期权腿记在 `unmatched_legs`。公开行情获取失败时保留错误标记。此流程不向交易所发单。

`analysis.strategies` 按每个独立策略记录获利或对冲机制、交易腿、方向、时态、作者披露的数值和限制。可识别稳定币折溢价、合成交叉汇率、跨场价差、资金费、期现基差、展期、相对价值和期权组合；遇到其他方法会保留具体策略名称。每项区分方法介绍、观察、条件计划、放弃、持仓、调整、平仓及收益回顾。短回复可以结合父帖澄清指代，示例规模与自述成交分别标注。

实时策略在分析后按已披露的场所和交易腿取盘口，目前覆盖 Binance 和 OKX 的现货及 USDT/USDC 报价的线性永续。`market.strategy_books` 按策略和腿的索引报告买一卖一、数量单位、请求与接收时间；`strategy_quote_count` 是取得报价的非期权腿数，`quote_count` 是匹配的 OKX 期权报价数。行情不可得、交易场所或产品不明、仅介绍方法或回顾历史时会标注原因。合成比价本身不会增加一条虚构的成交腿。旧版记录可继续读取。

`live` 表示轮询发现的帖子；`replay` 用同一模型流程处理指定旧帖。回放的 OKX 期权盘口采于运行时，其他策略腿不回填当年的盘口。若同一回放已成功，重复调用返回已保存结果；添加 `--refresh` 可替换该回放。分析中断会保留第一份行情和待处理任务，实时任务会退避重试。用 `analysis list` 查看任务错误和重试次数。`watch remove HANDLE` 会停止该作者的新任务，`cache purge --username HANDLE` 可以删除其本地分析。

Windows 安装运行环境后，可用 PowerShell 运行 `./deploy/install-windows-monitor.ps1`。它注册当前用户登录时启动的计划任务并立即运行，名称为 `XIntel Monitor`。查看状态用 `Get-ScheduledTask -TaskName 'XIntel Monitor'`。Linux 使用下方的 systemd 用户服务。若后台环境找不到 Codex，可在启动服务的环境中设置 `XINTEL_CODEX_BIN` 为已登录用户的 Codex 原生可执行文件绝对路径。

## Linux 安装与运行

需要 Python 3.11+、带 FTS5 的 SQLite、uv 和 systemd 用户管理器。以下命令在仓库根目录运行。固定依赖在 `uv.lock` 中。安装位置和服务文件的 ExecStart 对应。系统服务使用独立于源码目录的非可编辑安装。

```sh
install -d -m 700 "$HOME/.local/share/xintel" "$HOME/.config/xintel"
export UV_PROJECT_ENVIRONMENT="$HOME/.local/share/xintel/venv"
uv sync --frozen --no-dev --no-editable
export PATH="$UV_PROJECT_ENVIRONMENT/bin:$PATH"
xintel --json doctor
install -d "$HOME/.config/systemd/user"
install -m 644 deploy/xintel.service "$HOME/.config/systemd/user/xintel.service"
test -e "$HOME/.config/xintel/service.env" || install -m 600 deploy/service.env.example "$HOME/.config/xintel/service.env"
systemctl --user daemon-reload
```

完成本机认证并确认目标后可使用以下管理命令。长期无登录运行取决于服务器是否启用了用户 lingering。此次工作未指定生产服务器。

```sh
systemctl --user enable --now xintel
systemctl --user status xintel
journalctl --user -u xintel
systemctl --user restart xintel
systemctl --user stop xintel
```

卸载时先 `systemctl --user disable --now xintel`，移除自己安装的 `~/.config/systemd/user/xintel.service`，再 `systemctl --user daemon-reload`。随后可移除专用安装目录 `~/.local/share/xintel/venv`。凭据、状态数据库和导出文件可按需要单独保留或删除。

## Codex 与 Claude Code

本机可从 PowerShell 运行 `.\codex-xintel.ps1`，为这次 Codex CLI 会话加载只读服务。若需重建本机 Windows 运行环境，在安装了 uv 的 PowerShell 中设置 `$env:UV_PROJECT_ENVIRONMENT = Join-Path $env:LOCALAPPDATA 'XIntelligenceService/venv'`，从项目目录运行 `uv sync --frozen --no-dev --no-editable --reinstall-package xintel`。

两个客户端都启动 `xintel mcp` stdio 子进程。填写真实绝对路径，例如 Linux 的 `/home/USER/.local/share/xintel/venv/bin/xintel`。桌面主进程需能读取其本地会话文件。要连接远程 Linux，可把客户端 stdio 命令指向已有授权、无交互登录的 SSH 会话，例如 `ssh -T HOST /absolute/path/to/xintel mcp`。默认不监听网络端口。

```sh
codex mcp add xintel -- /absolute/path/to/xintel mcp
claude mcp add --scope local --transport stdio xintel -- /absolute/path/to/xintel mcp
```

本机核对配置语法的客户端为 Codex CLI 0.162.1、Claude Code 2.1.294。安装命令供选用，项目不会替用户修改全局 Agent 配置。工具清单为 `x_search`、`x_get_user`、`x_get_user_timeline`、`x_get_post`、`x_search_local`、`x_list_watched_users`、`x_get_recent_events`、`x_get_status`。ChatGPT 的远程自定义 MCP 接入需要另行验证，此实现只提供 stdio。[Codex MCP 文档](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

## 离线验证

在源码目录运行 `uv sync --frozen` 和 `uv run --frozen pytest -q`。测试使用临时状态目录、合成帖子、模拟上游以及真实的本地 stdio 子进程。实网测试需另外显式启用，方法见 [实网检查](tests/live/README.md)。测试与真实账号的验收结论见 [验证记录](VERIFICATION.md)。
