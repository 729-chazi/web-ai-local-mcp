# gemini-local-mcp

一个轻量、零域名、随用随开的 **本地 Streamable HTTP MCP 桥梁**，让 **Gemini 网页版（Custom MCP）** 直接读写你 Mac 上的本地/外接硬盘代码、读取 Antigravity Skills 与 `AGENTS.md`/`GEMINI.md` 规范，并异步执行 `xcodebuild`、`xcrun simctl`、`git` 等本地开发命令。

> **典型场景**：当你的 Google Antigravity 额度用完时，一键切到 Gemini 网页版（支持任意 Google 账号），继续原地接棒改代码、编译和调 iOS 模拟器，同时在终端和本机网页实时查看每一次文件改动与红绿 Diff。

## 核心特性

- **零域名一键启动**：通过 `cloudflared` 临时隧道自动生成 `https://...trycloudflare.com/mcp/<32位随机密钥>`，无需购买域名或配置复杂后台，用完关窗即断开。
- **跨盘与外接硬盘友好**：支持将默认工作区指向外接 SSD（如 `/Volumes/MySSD/Projects`），同时允许跨盘读取 `~/Library/Developer/Xcode/` 等本机日志与配置。
- **异步命令执行（支持多会话并发）**：`run_command` 基于 `asyncio.create_subprocess_exec` 异步运行，单个窗口跑长编译时不会阻塞其他 Gemini 会话读写文件；超时自动清理整个子进程组。
- **自动发现本地 Skills 与项目规范**：内置 `list_skills` / `read_skill`，自动扫描 `~/.gemini/antigravity/skills`、`~/.agents/skills` 以及项目内的 `GEMINI.md` / `AGENTS.md`。
- **实时改动可见性（终端播报 + 本机 Diff 监控页）**：
  - 终端窗口实时滚动播报每一次文件修改、写入与命令执行；
  - 内置仅限本机访问的监控网页 `http://127.0.0.1:8765/activity`（自动拦截一切公网/隧道访问返回 `403`），支持每 2 秒自动刷新与展开红绿代码对比（Diff）。
- **可选项：强制回复汇报改动清单**（默认关闭）：可通过环境变量 `MCP_REQUIRE_CHANGE_SUMMARY=1` 或启动参数 `--require-change-summary` 按需开启。
- **多层安全护栏 (`safety.py`)**：拦截 `sudo`、磁盘格式化、`rm -rf` 根目录/家目录/工作区根目录、以及写入 macOS 系统目录等高危操作。

## 快速开始（macOS）

### 1. 环境准备

- Python 3.10+
- [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/)（通过 Homebrew 安装）：
  ```bash
  brew install cloudflared
  ```

### 2. 克隆与配置

```bash
git clone https://github.com/729-chazi/gemini-local-mcp.git
cd gemini-local-mcp
cp .env.example .env
```

编辑 `.env`，把 `GEMINI_MCP_WORKSPACE` 改成你的项目文件夹路径（支持外接硬盘）：

```env
GEMINI_MCP_WORKSPACE=/path/to/your/projects
MCP_PORT=8765
# 可选：是否要求 Gemini 每次改完文件都在回复末尾列出改动清单（默认 0 关闭，设为 1 开启）
MCP_REQUIRE_CHANGE_SUMMARY=0
```

### 3. 一键启动

```bash
chmod +x start.sh
./start.sh
```

> **提示**：你也可以把 `start.sh` 复制或软链到桌面并改名为 `启动Gemini本地连接.command`，以后双击即可运行。

启动成功后，终端会自动把 `https://xxxx.trycloudflare.com/mcp/<32位密钥>` 复制到剪贴板，同时打印本机监控页地址 `http://127.0.0.1:8765/activity`。

### 4. 接入 Gemini 网页版

1. 打开 `gemini.google.com` → 左侧 **Customization（自定义）** → **Connected Services（已关联的服务）** → 点击右上角 **`+ Custom`**。
2. 粘贴刚才复制的 `https://...` 网址，点击下一步并同意连接（认证方式选无认证/直接连接，密钥已包含在路径中）。
3. 在浏览器新标签页打开 **`http://127.0.0.1:8765/activity`**，即可实时查看 Gemini 的每次文件改动与 Diff。

## 暴露的 MCP 工具一览

| 工具名 | 用途 |
| :--- | :--- |
| `list_files` | 列出目录与文件（默认指向 `GEMINI_MCP_WORKSPACE`，支持跨盘） |
| `read_file` | 带行号读取文本文件 |
| `search_files` | 跨文件关键词 / 正则搜索 |
| `write_file` | 新建或覆盖文本文件（自动记录 Diff） |
| `edit_file` | 精确片段替换（自动记录 Diff 与增删行数） |
| `run_command` | 异步执行本地终端命令（`xcodebuild`、`xcrun simctl`、`git`、`swift` 等，带安全黑名单与超时清理） |
| `list_skills` | 扫描并列出全局/项目 Skills 与 `GEMINI.md` / `AGENTS.md` |
| `read_skill` | 按名称或路径读取指定 `SKILL.md` 及附属文件 |

## 可选功能：强制回复列出改动清单（默认关闭）

如果你希望 Gemini 网页版每次修改文件后，**自动在回复结尾附上改动文件清单**，可通过以下任意一种方式开启：

- 在 `.env` 中设置 `MCP_REQUIRE_CHANGE_SUMMARY=1`
- 或直接启动时加参数：`python server.py --require-change-summary`

## 安全提醒

- 本工具设计为**个人开发机随用随开**：干完活请按 `Control + C` 或直接关闭终端窗口，隧道与本地服务会自动彻底退出。
- 请勿泄露 `.mcp_secret` 或正在运行中的 `trycloudflare.com` 网址；如需更换密钥，运行：
  ```bash
  .venv/bin/python server.py --rotate-secret
  ```
- 建议项目始终使用 Git 版本控制，方便随时 `git diff` 审查或回滚。

## License

[MIT](./LICENSE)
