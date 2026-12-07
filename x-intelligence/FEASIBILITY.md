# X Intelligence Service 可行性报告

2026-12-07 核验了 Windows 和 Linux 环境中的本地安装、上游代码和只读接口。网页访问对照覆盖公开账号、已获准关注的锁定账号以及未获准关注的锁定账号。已获准账号的网页版时间线和搜索均可见，未获准账号显示保护提示。独立进程的真实账号授权、锁定账号检索和线上翻页仍待验收。

## 安装前审查和上游行为

- 审查了 v0.1.46 的构建元数据、入口、读操作、cookie 初始化、网络客户端、事务初始化及迁移流程。Git 提交为 `4a3bdfc48158f29c84c061bf4ad33a0e44304dc2`。PyPI wheel 的 SHA-256 为 `620c2fd1eea4fde861604964bc6c3f82dd2a6100a7cb34582cbdd00fbcfbd269`。本地逐一核对了 wheel 内 41 个 Python 源文件与该提交。使用独立虚拟环境。 [上游源码](https://github.com/tangivis/twitter-mcp/tree/4a3bdfc48158f29c84c061bf4ad33a0e44304dc2) · [发布页](https://pypi.org/project/twikit-mcp/0.1.46/)
- `--version` 返回 0.1.46，`list` 列出 62 个工具，含账号写操作。CLI 的 `call` 在成功时输出工具的 JSON 字符串，`list` 与错误路径是文本。缺文件时 stderr 是 traceback。取用户、搜索、时间线三个只读命令均在本地读取凭据阶段停止。在该进程的环境变量和默认路径都没有预配置会话。
- `TWITTER_COOKIES` 接受文件路径，文件含会话和 CSRF 字段。网页会话无法直接用于独立进程。上游传入无域名的 cookie 字典，并在初始化阶段复用同一个 HTTP 客户端访问 X 页面、静态资源和迁移目标。这条路径需要按出站目的地主机保护会话。视频下载还含临时 cookie 文件及外部程序，XChat 和账号写工具均超出本项目范围。
- 依赖含内嵌 Twikit、HTTPX、MCP SDK、解析库和 JS 解释器。审查覆盖本项目涉及的路径，未做全依赖安全认证。上游内嵌了针对历史 KEY_BYTE 问题的修复，每次网页接口变更仍可能使初始化失败。缺凭据的命令不会运行到此处。[维护记录](https://github.com/tangivis/twitter-mcp/blob/v0.1.46/docs/VENDORING.zh.md) · [Twikit 历史问题](https://github.com/d60/twikit/issues/408)
- 上游的 `search_tweets` 和 `get_user_tweets` 均丢弃底层分页游标，且返回字段不足以安全判断帖子保护状态。底层客户端支持 cursor，真实续页需要实测。

## 部署判断与替代路径

X 的条款要求通过其发布的接口访问，抓取通常需要书面许可；自动化规则明确列举脚本操作网页的停号风险。此次网页核验并不能授权无人值守的网页采集。后台接入优先评估官方用户上下文授权和实际费用，单独核验其时间线、搜索覆盖及产品权限。官方搜索有独立的端点和授权要求。保护账号能在网页版被获准粉丝搜索，不能据此推断官方搜索同样覆盖。浏览器读取可用于人工按需复核，但依赖已登录桌面，无法验证远程独立运行。[X 条款](https://x.com/en/tos) · [自动化规则](https://help.x.com/en/rules-and-policies/x-automation) · [官方时间线](https://docs.x.com/x-api/users/get-posts) · [官方搜索](https://docs.x.com/x-api/posts/search/introduction)

## 部署后的实网验收

在目标机器配置本地凭据后，先验证登录身份，再分别检验公开账号、已获准及未获准账号的时间线、搜索和翻页结果。[实网检查](tests/live/README.md)
