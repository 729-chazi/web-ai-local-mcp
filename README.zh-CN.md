# web-ai-local-mcp

[English](./README.md) | **简体中文**

一个轻量、**零域名、零 OAuth 配置、随用随开**的本地 **Streamable HTTP MCP 桥梁**，让支持远程 MCP 的网页版 AI（**Gemini 网页版**、**ChatGPT 网页版 Developer Mode** 等）直接读写你 Mac 上的本地 / 外接硬盘代码、加载本地 Skills 与 `AGENTS.md`/`GEMINI.md` 规范，并异步执行 `xcodebuild`、`xcrun simctl`、`git` 等开发命令。

> **为什么做这个工具？**
> 许多开发者同时拥有多个 AI 额度池（例如本地 IDE/CLI 额度用完，但网页版 AI 还有大量闲置额度）。与需要自购域名 + 配置 Cloudflare Access 零信任登录的重型方案不同，`web-ai-local-mcp` 主打 **10 秒启动、零域名、关窗即断**，让非运维背景的开发者也能立刻把网页版 AI 变成顺手的本地开发搭档。

## 🤖 一键让你的 AI Agent 自动安装或升级配置

不想自己手动敲命令？直接复制下面对应的一段提示词，发给你本地的 **Antigravity、Claude Code、Codex 或 Cursor**：

### 方案 A — 全新安装配置（v3.0.0）

```text
请帮我在 Mac 上安装并配置开源项目 https://github.com/729-chazi/web-ai-local-mcp，让我可以通过网页版 AI（如 Gemini 网页版 Custom MCP）读写本地项目文件：
1. 检查电脑是否已安装 Python 3.10+ 和 cloudflared（若缺少 cloudflared 请用 Homebrew 安装）。
2. 将仓库克隆到 ~/web-ai-local-mcp，复制 .env.example 为 .env，先询问我的项目目录路径（支持外接硬盘如 /Volumes/硬盘名/项目目录）并写入 LOCAL_MCP_WORKSPACE。
3. 可选开关（MCP_REQUIRE_CHANGE_SUMMARY、MCP_ALLOW_GUI_SUDO）默认保持关闭，除非我明确要求开启。
4. 给 start.sh 赋予可执行权限，并在桌面创建一个指向 start.sh 的双击启动软链（如 启动WebAI本地连接.command）。
5. 帮我启动测试，拿到 https://...trycloudflare.com/mcp/<密钥> 网址后，用简单的大白话一步步指导我：
   - 粘贴进 Gemini 网页版（+ Custom）并把工具权限设为「始终允许」；
   - 打开本机监控页 http://127.0.0.1:8765/activity；
   - 可选：在浏览器打开 http://127.0.0.1:8765/scripts/gemini-mcp-auto-resume.user.js 安装 v1.7.18 油猴自动续接与自动允许脚本，并在 /activity 设置面板按需开启 macOS 原生沙箱与多账号无头后台续接。
```

### 方案 B — 老用户一键升级并配齐多账号无头续接

```text
请帮我把本地已安装的 web-ai-local-mcp 升级到最新 v3.0.0 并配好新功能：
1. 拉取最新 main 分支（或同步运行目录），核对 Python 依赖（以及 v3.0 Playwright Worker 所需的 `npm ci`），确认当前没有运行中的委派请求、后台任务和文件写入后安全重启服务。
2. 校验 http://127.0.0.1:8765/activity 已显示 v3.0.0，并在 Chrome `chrome://extensions` 加载 `chrome-extension/`（Manifest V3 插件，或继续保留 v1.7.18 油猴脚本）。
3. 用大白话一步步指导我完成：
   - 在我用来开 Gemini 的每一个 Chrome 独立个人资料窗口里，分别打开 http://127.0.0.1:8765/scripts/gemini-mcp-auto-resume.user.js 更新油猴脚本到 v1.7.18（支持多账号按邮箱自动路由 + 自动点击 MCP 权限确认弹窗）；
   - 在 /activity 设置面板逐个选择账号点「登录账号」，登完对应 Google 账号后在 macOS 上按 Cmd+Q 彻底退出专用登录窗口；
   - 按需开启 macOS Seatbelt 沙箱开关，以及在设置面板生成手机只读监控链接或二维码。
```

## 真实适用范围

底层采用标准的 **MCP Streamable HTTP** 协议（路径内嵌 32 位随机密钥），理论上适用于**所有支持填写远程 HTTPS MCP 网址且允许无 OAuth 直接连接的客户端**：

| 客户端 | 支持情况 | 说明 |
| :--- | :--- | :--- |
| **Gemini 网页版** (`+ Custom`) | ✅ 已实测完整跑通 | 支持多账号切换、多会话并发，适合与 Google Antigravity 互补接棒 |
| **ChatGPT 网页版** (Developer Mode) | ✅ 协议兼容 | 支持 Streamable HTTP + `Authentication: None` |
| **其他远程 Streamable HTTP MCP 客户端** | ✅ 协议兼容 | 只要支持标准 Streamable HTTP 端点即可接入 |
| **Google AI Studio 网页版** | ❌ 暂不支持 | AI Studio 网页端目前尚未开放自定义远程 MCP 入口 |

## 核心特性

- **v2.3.0 全自动监工护栏系统（Auto-Orchestrator，`orchestrator/` + `work_gate`）**：专治网页版模型爱抢跑、漏同源、不反思、长对话忘规矩：
  - **动手前**：先读后改门禁（未读已有文件禁止直接修改）、单文件小改快车道（≤15 行零摩擦）、非平凡改动自动双检 + 免费 AI Studio 高思考红队质询（无硬伤自动解锁 `EXECUTE`，仅硬伤或超文件阈值暂停交用户拍板，超时/配额耗尽平滑降级）；
  - **干活中**：落盘前毫秒级语法硬校验（`.py` / `.json` / `.js` / `.mjs` + 可选 `MCP_AUTO_VERIFY_CMD`，错即拒写不损坏原文件）、同源调用雷达（有本地 `.codegraph` 索引时优先查图谱调用点，无索引或超时平滑回退 `git grep`，最多 5 条跨文件调用点 + `.web-ai-memory` 踩坑匹配）、防死磕自动退回 `PLAN` 态；
  - **收尾时**：按动作即时注入规则提醒、防遗忘极短状态心跳条、`git commit` 硬卡口（要求单测通过且完成独立审查，保留审计应急放行口）。所有开关均可在 `.env` 按需调整或一键降级为 `warn` / `off`。
- **零域名一键启动（Cloudflare HTTP/2 或 Tailscale Funnel 免费永久域名）**：默认内置 `cloudflared` 临时加密隧道（强制 `--protocol http2`，免注册账号、避免代理环境下 QUIC 断流导致 `530`），10 秒生成带 32 位随机密钥的 `https://...trycloudflare.com/mcp/<密钥>`；如果你想**免买域名也能拥有永久固定地址**，只需在 `.env` 设置 `MCP_TUNNEL_PROVIDER=tailscale`，即可通过前台 `tailscale funnel` 使用免费固定的 `https://<机器名>.<tailnet>.ts.net/mcp/<密钥>`。两种模式均为用完关窗即断。
- **跨盘与外接硬盘友好**：支持将默认工作区指向外接 SSD（如 `/Volumes/MySSD/Projects`），启动前自动检测外接硬盘是否挂载，同时支持跨盘读取 `~/Library/Developer/Xcode/` 等系统开发日志。
- **异步命令执行 & 后台长任务管理**：
  - `run_command` 基于 `asyncio.create_subprocess_exec` 异步运行（支持 `commands` 并行命令池、`background=True` 后台长任务与 `interactive=True` 交互式 stdin），单个窗口跑命令不会阻塞其他会话读写文件；
  - 统一工具 `background_job`（`wait`/`list`/`input`/`stop`）专治耗时较长的 `xcodebuild` / `swift test`，避免隧道超时与 `for/sleep` 轮询弹窗。
- **按项目自动归类 + 本机实时 Diff 监控页 (`/activity`) + 一键体检与免重启热切工作区**：
  - 默认严格仅限本机 `127.0.0.1` 访问（经过公网隧道直接 `403` 拦截），如需在手机上实时盯进度，可在设置面板一键生成带令牌的**手机只读监控链接或二维码**（严格禁止任何写操作、设置改动与管理动作）；
  - 内置**一键环境体检（Doctor）**（零 Shell 检查 Python/虚拟环境、工作区读写与磁盘空间、`.mcp_secret`/`.env` 权限、工具链、Seatbelt 沙箱、并发态与无头守护）与**免重启热切默认工作区**（无活跃后台任务与写入冲突时直接切换当前运行态及热重启期间的 `LOCAL_MCP_WORKSPACE`，无需重启服务、不更换隧道网址，也不改写 `.env`）；
  - 自动从文件路径或命令工作目录识别所属项目/仓库名（支持 Git 根目录与 worktree），自动持久化数据面板显示设置，支持**单次改动一键回滚**、检查点与 **Swarm 协作板**。
- **零额度阻塞委派模式 & 原生 CDP `--attach` 视觉验收（自 `v2.2.0` 引入，通过 `MCP_ENABLE_DELEGATE=1` 按需开启）**：
  - 让 Claude Code / Antigravity / Cursor 写完代码后，用一条 `scripts/delegate-to-gemini.py` 命令把测试验证、独立代码审查或本地截图/PDF 视觉验收（`--attach` 原生注入 Gemini 网页版）交给 Gemini 网页版执行，主 Agent 挂起等待 **0 token 消耗**，完工后仅收回完整结构化 JSON 报告（保留全部发现，256 KiB 本机资源安全边界）；多个号可同时复审，复审方还能分几轮自己读文件、搜代码、看仓库里的图片、要模拟器截图、搜完整测试日志再下结论；AI Studio 网页端所有委派模式默认均支持按需只读探索，日常调用请省略 `--explore-rounds`：没有固定总轮数，有新证据就继续，连续两轮没有新增或到总时限就停。旧 `--explore-rounds N` 仍兼容接收，但仅记录、不生效（包括 0）；代理传参不能自行限轮。确需主动限轮时，单独使用下方本机手动配置。未完成的报告会标记 `review_complete=false`，列出 `unchecked`（未查完的项）；遇到保护条件截断时另有 `explore_limit_hit`。已知未投递或未查证的项目不能被终稿空列表冲掉。只有尚未取证且未超原时限时才允许一次纯格式重试。报告原子保存在本机私有目录，返回 `report_id`；使用 `scripts/delegate-to-gemini.py --report <report_id>` 即可离线读取。超资源边界时标明 `report_complete=false`、原始及省略项计数，不能通过；存储失败或存在未查项也不能通过。活动监控独立展示整次委派起止、真正结论、耗时及已知追问轮数，与每轮网络响应分别记录。AI Studio 网页端单次完整输入超过 512 KiB 时明确停止，不静默截断，也不自动改走其他后端；请按 `--path` 拆分实际范围并分别验收。已发送但结果未确认时不会自动重复提交；只对明确未发送或确认拒绝的失败做有界恢复。

    **可选本机手动配置：** 默认不要创建 `~/.gemini-local-mcp/review-round-limit.json`，或写 `{"round_limit": null}`。用户确有固定轮次需求时，可单独建立私有普通文件，内容仅为 `{"round_limit": 6}`（1–8 的整数，0 关闭）；POSIX 上要求当前系统账户所有、文件权限 0600 或更严。同一系统账户的本地代理也能访问该文件，不能视为身份鉴权；未获用户明确要求，代理严禁自行修改。配置无效时先报错，不会悄悄启动无限轮。报告附 `explore_policy`；本机 `delegate-round-audit.jsonl` 仅记录请求/有效轮数与停止原因等元数据，不含提示词或仓库内容。审查仍按项目 `AGENTS.md` 和你指定的全局规则文件执行（附 `examples/CLAUDE_DELEGATE_RULE.md` 规则模板）。
- **多账号无头后台自动续接（油猴脚本 `v1.5.0` + 无头守护）**：
    **可选的原生子代理式句柄：** 在原委派命令加 `--start`，真实子进程认领后立即返回本机 run_id，不阻塞等待终稿。保留句柄，用 `scripts/delegate-to-gemini.py --poll <run_id> --wait-seconds 25` 有界等待（或省略 wait 参数即时查询），只回阶段、已确认追问响应、耗时和终态等元数据。并行时用 `--poll-many <run_id> <run_id> --wait-seconds 25` 一次查询1–8个不同的显式句柄，共用等待预算；任一结束、不可用或查询错误即返回全部已采样状态，其余任务继续运行。等待到点时最后样本至多约一个查询间隔前；不会派发或取消任何任务。后续等待可去掉已完成的句柄，附加 `--cwd` 会逐项核对冻结的目录身份。查询退出0不是审查通过。`--poll latest` 按原始启动时间选择当前工作目录原登记身份下的最新任务；显式 run_id 可跨调用接续同一任务，附加 `--cwd` 时仍严核目录身份。结束后用 `--resume <run_id>` 取完整结果，或 `--report <report_id>` 读完整报告。start/poll 退出 0 仅表示启动/查询成功，**不是**审查通过；必须检查终态 `review_passed` 与完整报告。启动确认不明时查询原句柄，勿重发。AI Studio 网页端若完整 JSON 仅被字符串或单元素数组外壳包裹，本地可无损解包，无需再调用 AI；已有查证后的确认回复若仍非有效终稿，原始脱敏响应会完整保存在本机私有证据记录中（每条256 KiB，不截断），符合条件时在同一已确认会话和原总预算内最多补一次纯格式纠正。已知发现和未查项保留，原结论不能证实完整时仍标未完成。可用 `--report <format-evidence-id>` 读取报告附件所指原证据；读取成功不是审核通过。阶段代表可确认的本机流程，不能证明网页 AI 的内部思考。Gemini 网页版通过已认证本机控制面的独立标识绑定原任务（标识不进入提示词或报告）。请同时更新本机服务和 CLI；旧服务不能确认新标识时，CLI 不会自动重发。轮询短暂断线时，只对已受理的原任务进行有界只读重连（连续最多三次、累计最多八次，不延长原等待期限），不会重复创建任务。权限丢失、原任务不存在或身份不符时明确未确认。超时或中断只结束本地等待，不按短 ID 自动发取消请求；原任务仍可能继续。只有观察到同一任务确实已取消，才确认本机取消；这不代表网页模型已经停止。默认阻塞流程不变。

  - 彻底解决 Gemini 网页版切后台标签页停顿、自动唤醒回合丢 MCP 工具的问题，全程不抢占桌面焦点；
  - 油猴脚本 `v1.5.0` 自动识别每个 Chrome 个人资料右上角登录的 Google 邮箱，将多账号并行会话精准路由到对应无头配置（`acct-1`、`acct-2` 等）；
  - 内置低内存启动参数、CDP 拦截图片/字体/音视频、阶梯退避巡检以及**空闲 3 分钟自动退出归零内存**。
  - 守护每轮沿用最多三次的原有检查预算：到期的活跃委派优先，两类任务都在等待时为普通观察保留一次；提前遇到登录或忙状态的观察也轮换调度顺序，但不记成检查成功；已移除或更换绑定的会话不会因排队中的观察被自动重新注册。不抢占在途请求，不提高频率或增加单轮检查次数。
- **macOS 原生 Seatbelt 沙箱（`sandbox-exec`）与零噪音改后钩子**：
  - 在 `/activity` 设置面板一键开关 `sandbox-exec`，拦截 Shell 命令写入 `~/.ssh`、`~/.gnupg`、`~/.aws`、Shell 配置文件与 `.git/hooks`；
  - 修改 `.py` / `.json` 后自动做确定性语法校验（合法时零输出不占上下文），并支持项目根目录 `.mcp-rules.json` 路径规则按会话去重提醒。
- **视觉截图质检与 Agent 读改提效套件**：
  - 内置 `capture_simulator`（iOS 模拟器截图）与 `capture_web_page`（无头 Chrome 网页截图 + 控制台/网络报错采集），以及统一批量读写/大纲/元信息 `read_file`、AST 符号体直读搜索 `search_files(mode="symbols")`、原子批量改完即验/回滚 `edit_file`、多 Agent 项目记忆、Git worktree 管理与跨窗口交接快照。
- **自动发现本地 Skills 与项目规范**：内置 `skills` 工具，按需自动扫描并读取 `~/.gemini/antigravity/skills`、`~/.agents/skills` 以及项目内的 `GEMINI.md` / `AGENTS.md`。
- **标准 MCP `ToolAnnotations`**：全部只读工具显式声明 `readOnlyHint: true, destructiveHint: false`，减少多余权限弹窗。
- **多层安全护栏 (`safety.py`)**：拦截 `sudo`、磁盘抹除/格式化、`rm -rf` 根目录/家目录/外接硬盘根目录/工作区根目录、以及写入 macOS 受保护系统目录（兼容 APFS 大小写不敏感）。

## 手动快速开始（macOS）

### 1. 环境准备

- Python 3.10+
- [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/)（默认免注册临时隧道，Homebrew 安装）：
  ```bash
  brew install cloudflared
  ```
- *（可选）* [Tailscale](https://tailscale.com/download) — 若希望**不买域名也能获得免费永久固定地址**（`https://<机器名>.<tailnet>.ts.net`），避免每次重启都在 Gemini 网页版删旧重加，安装并登录 Tailscale、在管理后台开启一次 MagicDNS 与 HTTPS/Funnel 后，在 `.env` 中设置 `MCP_TUNNEL_PROVIDER=tailscale` 即可（该模式下无需安装 `cloudflared`）。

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
MCP_REQUIRE_CHANGE_SUMMARY=0
MCP_ALLOW_GUI_SUDO=0
```

### 3. 一键启动

```bash
chmod +x start.sh
./start.sh
```

> **小白技巧**：在终端执行 `ln -s /你的仓库路径/web-ai-local-mcp/start.sh ~/Desktop/启动本地MCP连接.command` 创建桌面软链接，以后双击即可运行（`start.sh` 会自动解析软链真实目录；请勿单独复制 `start.sh` 到桌面）。

启动成功后，脚本会自动把 `https://xxxx.trycloudflare.com/mcp/<32位密钥>` 复制到剪贴板，同时打印本机监控页地址 `http://127.0.0.1:8765/activity`。

### 4. 接入 Gemini 网页版（含必看避坑指南）

1. 启动脚本打印出新网址后，**建议稍微等 5～10 秒**（等待 Cloudflare 临时域名 DNS 生效）。
2. 打开 `gemini.google.com` → 左侧 **Customization（自定义）** → **Connected Services / 关联应用** → 点击右上角 **`+ Custom`**。
3. 粘贴刚才复制的 `https://...` 网址，点下一步并同意连接（认证方式留空/无认证即可，密钥已在路径中）。
4. **强烈建议：把工具权限改成「始终允许」**
   连上之后，点进刚刚添加的自定义 MCP 应用详情页，将各项工具的权限统一切换为 **「始终允许」**，避免每次读写文件或跑命令反复弹窗。
5. 在 Mac 浏览器新开标签页访问 **`http://127.0.0.1:8765/activity`**，即可实时监控多项目的改动与红绿 Diff。

## 🚀 v1.14 新功能配置指南

### 1. 多账号无头后台自动续接（Gemini 网页版）

即使切走窗口、隐藏 Chrome 或用手机看进度，后台也能自动续接 Gemini 会话且不抢焦点：

1. **一键安装 / 更新油猴脚本（`v1.5.0`）**：启动服务后，在 Chrome 地址栏直接打开 `http://127.0.0.1:8765/scripts/gemini-mcp-auto-resume.user.js`，在 Tampermonkey 弹窗点「安装 / 更新」。
   - **多账号必看**：Chrome 的多个独立个人资料窗口**不共享** Tampermonkey 脚本，每个用来跑 Gemini 的 Chrome 个人资料窗口都要打开一次上述地址更新到 `v1.5.0`，再刷新已打开的 Gemini 标签页。
2. **在 `/activity` 逐个登录无头账号**：打开 `http://127.0.0.1:8765/activity` → 设置 → 无头后台续接：
   - 选中第一个账号（如 `acct-1`），点「登录账号」，在新弹出的专用 Chrome 窗口里登录对应 Google 账号并确认能进入 Gemini 对话页，然后切到该窗口按 **`Cmd+Q`** 彻底退出进程（macOS 仅点红叉不会退出进程）。
   - 切到第二个账号（如 `acct-2`），重复点击「登录账号」、登录对应邮箱并按 **`Cmd+Q`** 退出。
3. **后续全自动切换与节能休眠**：登录完成后无需再手动切下拉框，`v1.5.0` 会按页面右上角邮箱自动把各会话路由到对应账号；任意账号连续空闲满 3 分钟后，对应无头 Chrome 进程会自动退出归零内存。

### 2. 手机远程只读监控

打开 `http://127.0.0.1:8765/activity` → 设置 → 手机只读监控，一键生成带随机令牌的分享链接或二维码。手机扫码即可实时看进度、Diff 和 Swarm 看板，且所有写入、设置修改与高危审批接口在只读端均被硬拦截。

### 3. macOS 原生沙箱与 `.mcp-rules.json` 路径规则

- **原生沙箱**：在 `/activity` → 设置里一键开启 **macOS Seatbelt 沙箱**，所有 `run_command`（同步、并行与 `background=True`）自动套上 `sandbox-exec`，防止意外改写 `~/.ssh`、`~/.gnupg`、`~/.aws`、`~/.kube`、Shell 配置文件与 `.git/hooks`（并可通过 `LOCAL_MCP_EXTRA_PROTECTED_DIRS` 追加自定义保护目录）。
- **路径规则**：可在任意项目根目录放置 `.mcp-rules.json`，例如 `{"rules": [{"id": "ui", "glob": "src/**/*.swift", "note": "统一复用主题配色变量"}]}`，编辑命中文件时每会话仅提醒一次，零上下文膨胀。

## ⚠️ 必看避坑与常见问题

### 1. 重启终端换了新临时网址后，怎么在 Gemini 网页版更新？
**Gemini 网页版的自定义关联应用目前不支持直接修改已有连接的 URL。**
使用默认的 Cloudflare 临时隧道时，每次关闭终端窗口并重新启动都会分配一个新的 `trycloudflare.com` 网址，此时必须：
1. 在 Gemini 网页版的「关联应用」中**先删除旧的自定义连接**；
2. 再点击右上角 **`+ Custom`**，重新粘贴新网址并把权限设为 **「始终允许」**。
> **免重复粘贴小技巧**：若不想买域名又不想每次重启换网址，可在 `.env` 中设置 `MCP_TUNNEL_PROVIDER=tailscale` 启用 **Tailscale Funnel 免费永久 `*.ts.net` 域名**（前台运行，关闭终端窗口同样会自动断开公网入口）。

### 2. 添加网址时提示「无法访问 MCP 服务器。请检查网址」怎么办？
- 先等 **5～10 秒**再点一次“下一步”（临时域名刚创建时 DNS 解析可能略有延迟）；
- 把网址末尾的 `/mcp/<密钥>` 换成 `/health` 在本机浏览器打开测试：若看到 `{"status":"ok",...}` 说明隧道正常；
- 本项目 `start.sh` 已默认强制 `--protocol http2`，可显著减少代理环境下 QUIC 协议导致的 `530` 断连。

### 3. 同时开多个网页 AI 会话或多账号共用一条隧道会冲突吗？
- **不会互相挤掉线**：多会话甚至不同浏览器里的多个 Google 账号都可以共用同一条隧道 URL；监控页 `/activity` 会按所属项目自动归类并支持筛选。
- **使用建议**：并行窗口请尽量错开项目，避免两个窗口同时修改同一个代码文件或同时跑 `xcodebuild`。

### 4. 超长对话触发上下文压缩后，自动唤醒回合找不到本地 MCP 工具怎么办？
- **现象说明**：在 Gemini 网页版的超长对话中，一旦历史长度触及上限并触发上下文压缩，后续由后台子代理等触发的**内部自动唤醒回合**可能暂时丢失自定义 MCP 工具声明，表现为工具无法调用或返回 `not-found`。
- **恢复方式**：只需在对话框发送任意一条普通消息（如「继续」），宿主就会立刻重新同步自定义 MCP 连接器，无需每次手动 `@` 连接器名称。
- **最佳实践**：遇到超长历史会话时，建议直接新开一个干净的对话窗口，配合 `project_memory` 或 `handoff` 衔接项目上下文，即可保持全程不断连。

## 暴露的 MCP 工具一览（v2.11.0 — 默认 20 个 / 可选 25 个）

| 工具名 | 权限 | 用途 |
| :--- | :---: | :--- |
| `inspect_project` | 只读 | 一键项目速览：技术栈识别、Git 状态与近期提交、精简目录树、规范文档及 Skills/记忆/交接数量 |
| `codegraph_explore` | 只读 | 基于本机 `@colbymchenry/codegraph` 的高密度只读代码图谱探索（一次返回符号定义、源码片段、上下游调用链与影响面，支持受控 Git 仓库懒初始化与超时回退） |
| `check_diagnostics` | 只读 | 秒级只读编译器与语法诊断（Swift 走 `swiftc -parse` + 空闲回收 `sourcekit-lsp` 池，同时支持 Python/JSON/JS/TS；传目录自动抓 Git 脏文件） |
| `build_context_pack` | 只读 | 一键高密度上下文打包：自动串联代码图谱、上游调用方与 AST/大纲最小符号体，按字节预算去重打包并自动放行先读后改 |
| `run_readonly_script` | 只读 | 基于 Rust `pydantic-monty` 的只读「代码模式」隔离沙箱：无磁盘/网络权限，仅开放白名单只读查文件/搜代码/取大纲/查图谱函数，1 轮完成跨文件统计排查 |
| `list_files` | 只读 | 列出目录文件与文件夹（支持跨盘） |
| `read_file` | 只读 | 统一文件读取：单文件或 `files` 批量最多 10 个（默认 96 KB 动态注水预算）、会话内未改文件自动去重（`force=True` 可强制重读）、`symbol` 符号直读、负数倒序读尾行、`mode="outline"` 与 `mode="info"` |
| `search_files` | 只读 | 统一搜索：单次或 `queries` 最多 8 路并发，支持 `mode="matches"`（含 `context_lines`）、`mode="files"` 与 `mode="symbols"`（命中后直读最内层完整 AST 符号体） |
| `write_file` | 写入 | 新建或覆写 UTF-8 文本文件（自动建父目录、记录 Diff 与撤销快照） |
| `edit_file` | 写入 | 统一原子编辑：单处替换或 `edits` 最多 16 处跨文件原子修改（支持顶层默认 `path`），可选 `verify_command` 改完即验与 `rollback_on_verify_fail=True` 失败自动回滚 |
| `run_command` | 写入 | 异步本地命令执行：单条命令、`commands` 最多 6 路并行池、`background=True` / `interactive=True` 后台长任务、`output_mode="auto"`（脱敏落盘 + 错误簇摘要）与可选 macOS Seatbelt 沙箱 |
| `background_job` | 写入 | 统一后台任务监控与控制：`action="wait"`（留空列出全部、`timeout_seconds=0` 瞬时快照或长轮询 1–6 个任务）、`"list"`、`"stop"` 终止进程树或 `"input"` 写入 stdin |
| `read_image` | 只读 | 读取本地图片（PNG/JPG/WebP/GIF）返回标准 MCP `ImageContent`（macOS 下自动 `sips` 缩放）；支持 `question` + `LOCAL_MCP_VISION_CMD` 钩子兼容纯文本客户端 |
| `capture_simulator` | 只读 | 一键截取已启动的 macOS iOS 模拟器画面（可选附带视觉质检） |
| `capture_web_page` | 只读 | 一键截取无头 Chrome 网页截图并同步采集控制台与网络报错 |
| `ask_local_ai` | 只读 | 调用本地多模态 AI 查看本机截图、图片、PDF 或文本文件（`prompt`+`files` 或批量 `tasks`），通过外部 CLI（`LOCAL_MCP_EXTERNAL_AI_CMD`）或内置无头 AI Studio 网页免费通道执行 |
| `skills` | 只读 | 按需检索（`name=""`）或读取（`name="..."`）本地/项目 `SKILL.md` 技能与 `AGENTS.md`/`CLAUDE.md`/`GEMINI.md` |
| `project_memory` | 写入 | 统一跨 Agent 项目记忆（`.web-ai-memory/`）：`action="list"`、`"read"`（按 `memory_id`）或 `"save"` |
| `handoff` | 写入 | 统一跨窗口/跨账号交接快照：`action="load"`、`"list"`、`"recent"`（`HANDOFF.md` + git）、`"save"` 或 `"clear"` |
| `work_gate` | 写入 | 全自动监工护栏状态机（`status`、`submit_plan`、`approve_plan`、`mark_review`、`bypass_commit`、`reset`） |
| `worktree_manage` *(可选)* | 写入 | 仅在开启 `MCP_ENABLE_WORKTREE=1` 或 `MCP_ENABLE_SWARM_TOOLS=1` 时暴露，管理隔离 Git worktree |
| `swarm` *(可选)* | 写入 | 仅在开启 `MCP_ENABLE_SWARM=1` 或 `MCP_ENABLE_SWARM_TOOLS=1` 时暴露，实时渲染到 `/activity` 的多代理共享协作板 |
| `run_admin_command` *(可选)* | 写入 | 仅在开启 `MCP_ALLOW_GUI_SUDO=1` 时暴露，通过 macOS 原生确认框与密码/指纹框授权执行 |
| `get_pending_task` *(可选)* | 只读 | 仅在开启 `MCP_ENABLE_DELEGATE=1` 时暴露，领取本地代理委派的待执行任务 |
| `report_task_done` *(可选)* | 写入 | 仅在开启 `MCP_ENABLE_DELEGATE=1` 时暴露，回传委派任务的结构化验收报告 |

## 通用玩法（不止写代码！）

作为通用的本地工作站桥梁，只要你电脑上装了对应工具或技能，网页版 AI 都能直接帮你在本地落地：
* **软件开发与视觉排查**：跨盘/外接硬盘读写代码、后台跑编译测试，并用 `read_image` 直接看模拟器或网页截图调 UI。
* **本地生成 PPT / Word / PDF**：直接在你指定的本地文件夹里运行 Python/Node 脚本生成 `.pptx`、`.docx`、`.pdf`，还能渲染成图片让网页 AI 自己检查排版。
* **调用本机已登录的任意 CLI**：例如直接调用你电脑上已经登录好的 `lark-cli`（飞书文档/表格/日程）、`gh`（GitHub）、`obsidian` 等命令行工具，无需把各种 Token 暴露给网页聊天窗口。

## 可选功能（默认均关闭）

1. **强制回复列出改动清单**：在 `.env` 中设置 `MCP_REQUIRE_CHANGE_SUMMARY=1`（或启动加 `--require-change-summary`）。
2. **macOS 原生弹窗授权管理员命令（`sudo`）**：在 `.env` 中设置 `MCP_ALLOW_GUI_SUDO=1`（或启动加 `--allow-gui-sudo`）。执行前先在 Mac 桌面弹出完整命令确认框，再由 macOS 系统原生密码/指纹框授权——**密码全程不经过 AI 也不落盘**，且毁灭性红线命令依然死锁拦截。
3. **可插拔本地视觉代理桥（`LOCAL_MCP_VISION_CMD`，专为 Gemini 网页版等无法接收 MCP 图片的客户端准备）**：在 `.env` 中配置本机任意视觉 CLI 命令模板（使用 `{image}` 与可选 `{prompt}` 占位符，例如无头浏览器视觉桥、本地 Ollama/MLX 多模态模型或 API 脚本）。开启后，AI 调用 `read_image(path, question=...)` 会安全调用该命令（`shell=False`）并将看图质检报告直接附在纯文本返回值里，绕开 Gemini 网页版丢弃 `ImageContent` 图片块的限制。

## ⚠️ 安全定位与必读提醒

> **重要定位：本工具仅为「临时隧道、随用随开」，不适合 24 小时长期开启！**
> 为了实现零域名、10 秒上手的极简体验，本项目采用「32 位随机路径密钥 + 临时隧道」替代 OAuth 登录：
> - **用完请务必立刻关掉终端窗口**（按 `Control + C` 或直接关闭窗口），本地服务与 Cloudflare 隧道会同时彻底销毁，公网入口归零。
> - **切勿将正在运行中的完整 `trycloudflare.com/mcp/<密钥>` 网址分享或截屏发到公开平台**——在窗口关闭前，拿到该完整链接的人都能直接调用你的本地工具。
> - 如果你的需求是 **24 小时常驻公网的固定服务**，请改用带完整 OAuth / Cloudflare Zero Trust Access 身份认证的方案。

详细安全模型见 [SECURITY.md](./SECURITY.md)。如需随时更换 32 位随机密钥，运行：

```bash
.venv/bin/python server.py --rotate-secret
```

## 本工具的局限

为了避免踩坑，以下是 `web-ai-local-mcp` **做不到的事情**以及实际使用中可能遇到的边界限制：

1. **不支持交互式终端与密码输入（无 PTY）**：所有命令都在非交互子进程中运行，无法使用 `vim`、`top`、交互式 `ssh` 登录，也无法中途手动输入 `y/N` 或密码；相关 CLI 需要加非交互参数（如 `-y`、`--yes`、`--non-interactive`）。
2. **Gemini 网页版原生不支持接收 MCP 图片块**：`read_image` 虽然按标准 MCP `ImageContent` 返回图片，但 Gemini 网页版当前的自定义 MCP 客户端会丢弃图片块，只传回文本。**应对方式**：日常可手动粘贴截图到对话框；如需让 AI 跑完模拟器/真机截图后自动看图验收，请在 `.env` 中配置专为该限制设计的可选视觉代理钩子 **`LOCAL_MCP_VISION_CMD`**，让 `read_image(path, question=...)` 直接返回文本版视觉质检报告（在 Claude Desktop / Code 等原生支持 `ImageContent` 的客户端中无需配置即可直接看图）。
3. **不是桌面 GUI 模拟点击工具**：无法控制鼠标键盘、操作图形界面窗口或代过验证码；手机真机或桌面自动化测试需要通过命令行工具链驱动（如 `xcodebuild`、`xcrun devicectl`、`xcrun simctl`、Playwright 等），并输出结构化文本或 JSON 日志供 AI 分析。
4. **单次命令超时、输出截断与后台并发上限**：`run_command` 默认单次超时 120 秒，耗时较长的构建或测试必须改用 `run_command(background=True)` 配合 `background_job(action="wait", ...)` 异步等待（最多同时运行 10 个后台任务）；大文件读取与命令输出均设上限截断，不适合一次性吐出几十 MB 原始日志。
5. **每次重启都要换新网址，不适合 24 小时常驻**：Cloudflare 临时隧道每次重启都会生成新的随机 `trycloudflare.com` 域名，而 Gemini 网页版暂不支持修改已有自定义连接的 URL，每次重启都必须先删旧连接再重新 `+ Custom`；同时无 OAuth 鉴权，不能长期挂在公网。
6. **超长对话压缩后的平台侧断连边界**：在 Gemini 网页版超长会话触发上下文压缩后，由后台子代理触发的内部自动唤醒回合可能暂时丢失自定义 MCP 工具声明，需发送一条普通消息或新开干净窗口恢复。
7. **仅原生编辑文本文件且拦截敏感路径**：`read_file`、`edit_file`、`write_file` 仅面向 UTF-8 文本文件，二进制文件（PDF、DOCX、PPTX、图片等）需通过 `run_command` 调用本地脚本生成或处理；安全护栏会硬拦截受保护系统目录、`.env.secrets`、`.mcp_secret` 及危险删除命令。
8. **跨平台能力差异**：Windows 完整支持文件读写、PowerShell 命令执行、后台进程树清理、密钥隔离与监控页资源管理器定位，但 `run_admin_command`（原生弹窗提权）与 `read_image` 的 `sips` 自动缩放仅支持 macOS。
9. **暂未接入原生 MCP Tasks 协议**：上游 Python `mcp` SDK 尚未提供原生 MCP Tasks 装饰器，当前通过 `run_command(background=True)` 与 `background_job` 实现异步后台任务。

## License

[MITNC-1.1](./LICENSE)
