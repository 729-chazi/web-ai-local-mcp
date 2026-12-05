# Changelog

All notable changes to `web-ai-local-mcp` are documented in this file.

## [v1.3.0] - 2026-12-05

### Added
- **后台长任务管理 (`start_background_command` & `get_background_job`)**：支持将耗时较长的 `xcodebuild` / `swift test` 等命令放入后台运行并立即返回 `job_id`，通过纯只读的 `get_background_job` 等待进度并读取最新日志尾部，避免隧道超时和 `for/sleep` 轮询触发的风控弹窗。
- **可选的 macOS 原生弹窗授权 `sudo` (`MCP_ALLOW_GUI_SUDO=1`)**：默认关闭；开启后暴露 `run_admin_command`，先在 Mac 桌面弹出完整命令确认框，再由 macOS 系统原生密码/指纹框完成授权，密码全程不经过 AI 也不落盘，且毁灭性红线命令依然死锁拦截。
- **标准 MCP `ToolAnnotations`**：为 5 个只读工具标明 `readOnlyHint: true, destructiveHint: false`，减少网页 AI 误将只读操作归入「写入/删除」及多余的权限弹窗。
- **本机实时改动监控页 (`/activity`)**：
  - 严格限制仅本机 `127.0.0.1` 访问（经过 Cloudflare 隧道直接 `403` 拦截）；
  - 自动按所属项目/仓库名归类（支持 Git 根目录与 worktree），解决无状态 MCP 客户端会话分裂问题，并支持点击 `✎` 自定义标签名；
  - 默认展示全部操作（含读取/搜索/Skills），支持一键切换「只看文件改动 & 命令」并展开查看红绿代码 Diff。
- **可选的回复改动清单开关 (`MCP_REQUIRE_CHANGE_SUMMARY=1`)**：默认关闭，按需开启。

### Changed
- 项目正式更名为 `web-ai-local-mcp`，支持通用环境变量 `LOCAL_MCP_WORKSPACE`（兼容旧变量 `GEMINI_MCP_WORKSPACE`）。
- `start.sh` 默认强制使用 `cloudflared --protocol http2`，避免代理环境下 QUIC 断流导致 `530` 报错。
- 完善 `README.md` 实战避坑指南（包括 Gemini 网页版更新临时网址需先删后加、连上后将工具权限改为「始终允许」等）。

## [v1.0.0] - 2026-12-05

### Added
- 首个开源版本：基于 Streamable HTTP + `cloudflared` 零域名临时隧道 + 32 位随机路径密钥的本地 MCP 桥梁。
- 支持跨盘/外接硬盘文件读写、正则搜索、异步 `run_command` 命令执行、Antigravity Skills / `AGENTS.md` 自动发现与破坏性命令安全护栏。
