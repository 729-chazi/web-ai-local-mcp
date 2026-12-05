# web-ai-local-mcp

一个轻量、**零域名、零 OAuth 配置、随用随开**的本地 **Streamable HTTP MCP 桥梁**，让支持远程 MCP 的网页版 AI（**Gemini 网页版**、**ChatGPT 网页版 Developer Mode** 等）直接读写你 Mac 上的本地 / 外接硬盘代码、加载本地 Skills 与 `AGENTS.md`/`GEMINI.md` 规范，并异步执行 `xcodebuild`、`xcrun simctl`、`git` 等开发命令。

> **为什么做这个工具？**
> 许多开发者同时拥有多个 AI 额度池（例如本地 IDE/CLI 额度用完，但网页版 AI 还有大量闲置额度）。与需要自购域名 + 配置 Cloudflare Access 零信任登录的重型方案不同，`web-ai-local-mcp` 主打 **10 秒启动、零域名、关窗即断**，让非运维背景的开发者也能立刻把网页版 AI 变成顺手的本地开发搭档。

## 真实适用范围

底层采用标准的 **MCP Streamable HTTP** 协议（路径内嵌 32 位随机密钥），理论上适用于**所有支持填写远程 HTTPS MCP 网址且允许无 OAuth 直接连接的客户端**：

| 客户端 | 支持情况 | 说明 |
| :--- | :--- | :--- |
| **Gemini 网页版** (`+ Custom`) | ✅ 已实测完整跑通 | 支持多账号切换、多会话并发，适合与 Google Antigravity 互补接棒 |
| **ChatGPT 网页版** (Developer Mode) | ✅ 协议兼容 | 支持 Streamable HTTP + `Authentication: None` |
| **其他远程 Streamable HTTP MCP 客户端** | ✅ 协议兼容 | 只要支持标准 Streamable HTTP 端点即可接入 |
| **Google AI Studio 网页版** | ❌ 暂不支持 | AI Studio 网页端目前尚未开放自定义远程 MCP 入口 |

## 核心特性

- **零域名一键启动（强制 HTTP/2）**：内置 `cloudflared` 临时加密隧道（默认强制 `--protocol http2`，避免代理环境下 QUIC 断流导致 `530` 报错），10 秒生成带 32 位随机密钥的 `https://...trycloudflare.com/mcp/<密钥>`，用完关窗即断。
- **跨盘与外接硬盘友好**：支持将默认工作区指向外接 SSD（如 `/Volumes/MySSD/Projects`），启动前自动检测外接硬盘是否挂载，同时支持跨盘读取 `~/Library/Developer/Xcode/` 等系统开发日志。
- **异步命令执行（多会话并发不互相卡住）**：`run_command` 基于 `asyncio.create_subprocess_exec` 异步运行，单个会话跑长编译时不会阻塞其他会话读写文件；超时自动清理整个子进程组。
- **按项目自动归类 + 本机实时 Diff 监控页**：
  - 自动从文件路径或命令工作目录识别所属项目/仓库名（支持识别 Git 根目录与 worktree），分配独立彩色标签（如 `MyApp`、`web-ai-local-mcp`），避免无状态 MCP 客户端每次调用都产生冗余会话；
  - 终端窗口实时滚动播报 `[时间] [MyApp] ✏️ 修改文件：...`；
  - 内置严格仅限本机访问的监控网页 `http://127.0.0.1:8765/activity`（经过公网隧道的访问直接 `403` 拦截），支持**按项目一键筛选**、**点击 `✎` 自定义标签名**以及展开查看**红绿代码对比（Diff）**。
- **自动发现本地 Skills 与项目规范**：内置 `list_skills` / `read_skill`，自动扫描 `~/.gemini/antigravity/skills`、`~/.agents/skills` 以及项目内的 `GEMINI.md` / `AGENTS.md`。
- **可选项：强制 AI 在回复末尾汇报改动清单**（默认关闭）：可通过 `.env` 设置 `MCP_REQUIRE_CHANGE_SUMMARY=1` 或启动参数 `--require-change-summary` 按需开启。
- **多层安全护栏 (`safety.py`)**：拦截 `sudo`、磁盘抹除/格式化、`rm -rf` 根目录/家目录/外接硬盘根目录/工作区根目录、以及写入 macOS 受保护系统目录等高危操作。

## 快速开始（macOS）

### 1. 环境准备

- Python 3.10+
- [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/)（Homebrew 安装）：
  ```bash
  brew install cloudflared
  ```

### 2. 克隆与配置

```bash
git clone https://github.com/729-chazi/web-ai-local-mcp.git
cd web-ai-local-mcp
cp .env.example .env
```

编辑 `.env`，设置你的项目目录路径（支持外接硬盘）：

```env
LOCAL_MCP_WORKSPACE=/path/to/your/projects
MCP_PORT=8765
# 可选：是否要求 AI 每次改完文件都在回复末尾列出改动清单（默认 0 关闭，设为 1 开启）
MCP_REQUIRE_CHANGE_SUMMARY=0
```

### 3. 一键启动

```bash
chmod +x start.sh
./start.sh
```

> **小白技巧**：可以把 `start.sh` 复制或软链到桌面并改名为 `启动本地MCP连接.command`，以后双击即可运行。

启动成功后，脚本会自动把 `https://xxxx.trycloudflare.com/mcp/<32位密钥>` 复制到剪贴板，同时打印本机监控页地址 `http://127.0.0.1:8765/activity`。

### 4. 接入 Gemini 网页版（含必看避坑指南）

1. 启动脚本打印出新网址后，**建议稍微等 5～10 秒**（等待 Cloudflare 临时域名 DNS 生效）。
2. 打开 `gemini.google.com` → 左侧 **Customization（自定义）** → **Connected Services / 关联应用** → 点击右上角 **`+ Custom`**。
3. 粘贴刚才复制的 `https://...` 网址，点下一步并同意连接（认证方式留空/无认证即可，密钥已在路径中）。
4. **强烈建议：把工具权限改成「始终允许」**
   连上之后，点进刚刚添加的自定义 MCP 应用详情页，在 **「应用操作」** 下将 **`写入/删除`** 以及列表中的各项工具（`List files`、`Read file`、`Edit file`、`Run command` 等）的权限统一切换为 **「始终允许」**。否则 AI 每次读文件或改代码都会反复弹出确认框，严重打断工作流。
5. 在 Mac 浏览器新开标签页访问 **`http://127.0.0.1:8765/activity`**，即可实时监控多会话的文件改动与红绿 Diff。

## ⚠️ 必看避坑与常见问题

### 1. 重启终端换了新临时网址后，怎么在 Gemini 网页版更新？
**Gemini 网页版的自定义关联应用目前不支持直接修改已有连接的 URL。**
每次关闭终端窗口并重新启动后，Cloudflare 临时隧道都会分配一个新的 `trycloudflare.com` 网址，此时必须：
1. 在 Gemini 网页版的「关联应用」中**先删除旧的自定义连接**；
2. 再点击右上角 **`+ Custom`**，重新粘贴新网址并把权限设为 **「始终允许」**。

### 2. 添加网址时提示「无法访问 MCP 服务器。请检查网址」怎么办？
- 先等 **5～10 秒**再点一次“下一步”（临时域名刚创建时 DNS 解析可能略有延迟）；
- 把网址末尾的 `/mcp/<密钥>` 换成 `/health` 在本机浏览器打开测试：若看到 `{"status":"ok",...}` 说明隧道正常；
- 本项目 `start.sh` 已默认强制 `--protocol http2`，可显著减少代理环境下 QUIC 协议导致的 `530` 断连。

### 3. 同时开多个网页 AI 会话会互相冲突吗？
- **不会互相挤掉线**：`server.py` 支持多会话并发，且 `run_command` 为异步非阻塞执行；监控页 `/activity` 会为每个会话分配独立彩色标签（`会话 #1`、`会话 #2`）并支持按会话筛选。
- **使用建议**：可以放心在不同会话里并行处理**不同项目**，或一个只读分析、一个写代码；但请避免两个会话同时修改同一个代码文件或同时跑 `xcodebuild` / 操控同一台模拟器。

## 暴露的 MCP 工具一览

| 工具名 | 用途 |
| :--- | :--- |
| `list_files` | 列出目录与文件（默认指向 `LOCAL_MCP_WORKSPACE`，支持跨盘） |
| `read_file` | 带行号读取文本文件 |
| `search_files` | 跨文件关键词 / 正则搜索 |
| `write_file` | 新建或覆盖文本文件（自动记录 Diff 与所属会话） |
| `edit_file` | 精确片段替换（自动记录 Diff、增删行数与所属会话） |
| `run_command` | 异步执行本地终端命令（`xcodebuild`、`xcrun simctl`、`git`、`swift` 等，带安全黑名单与超时清理） |
| `start_background_command` | 启动耗时较长的后台任务（如 `xcodebuild` / `swift test`），立即返回 `job_id`，避免隧道超时 |
| `get_background_job` | 纯只读等待并查询后台任务状态与最新日志（替代 `for/sleep` 轮询，避免触发重复命令风控弹窗） |
| `list_skills` | 扫描并列出全局/项目 Skills 与 `GEMINI.md` / `AGENTS.md` |
| `read_skill` | 按名称或路径读取指定 `SKILL.md` 及附属文件 |

## 可选功能（默认均关闭）

1. **强制回复列出改动清单**：如果你希望网页 AI 每次改完文件后自动在回复末尾附上改动清单，可在 `.env` 中设置 `MCP_REQUIRE_CHANGE_SUMMARY=1`（或启动加 `--require-change-summary`）。
2. **macOS 原生弹窗授权管理员命令（`sudo`）**：默认关闭。若开发过程中偶尔需要执行管理员命令（如修复 Xcode / iOS 模拟器运行时权限），可在 `.env` 中设置 `MCP_ALLOW_GUI_SUDO=1`（或启动加 `--allow-gui-sudo`）。启用后会暴露 `run_admin_command` 工具：执行前会先在 Mac 桌面弹出完整命令确认框，再由 macOS 系统原生密码/指纹框授权——**密码全程不经过 AI 也不落盘**，且抹盘/删根目录等红线命令依然死锁拦截。

## 安全提醒

- 本工具定位为**个人开发机随用随开**：干完活请按 `Control + C` 或直接关闭终端窗口，隧道与本地服务会立刻退出。
- 请勿泄露 `.mcp_secret` 或正在运行的 `trycloudflare.com` 网址；如需更换密钥，运行：
  ```bash
  .venv/bin/python server.py --rotate-secret
  ```
- 建议项目始终使用 Git 版本控制，方便随时审查或回滚。

## License

[MIT](./LICENSE)
