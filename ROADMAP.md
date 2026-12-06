# web-ai-local-mcp 迭代路线图与分批执行计划

## 执行纪律

每个批次严格只做一个独立功能，必须走完以下闭环后才能进入下一批次：

1. 功能设计与代码实现
2. 语法检查与边界单元测试
3. 派发独立子代理做代码与安全审查
4. 修复全部 High / Medium 问题并复核清零
5. 同步本地运行目录、提交 Git 并推送发布

---

## 分批排期

### ✅ Batch 1：跨会话 / 跨账号项目级按需记忆库（Project Memory — 已完成于 v1.5.0）
- **目标**：换新会话、换账号、甚至换不同家网页版 AI，只要操作本地同一个项目，都能延续该项目积累的踩坑经验、环境约定与架构决策。
- **核心设计**：
  - 记忆以结构化 Markdown 卡片保存在项目本地目录（如 `.web-ai-memory/`，默认建议仅本地私有或按需随仓库共享），单条记忆包含 `id`、`title`、`category`、`tags`、`updated_at` 与正文。
  - 遵循与 Skills 相同的**按需加载原则**，绝不把整库塞进上下文：
    - `list_project_memory(project_path, query="", tag="")`：默认只返回精简标题、标签与单行摘要索引，支持关键词分词与标签检索；
    - `read_project_memory(project_path, memory_id)`：按需读取单条完整记录；
    - `save_project_memory(project_path, title, category, content, tags, memory_id="")`：新增或更新一条项目记忆。
  - 首次进入项目时，复用现有首次规则提醒机制，顺带提示「该项目已有 N 条本地记忆，需要时调用 `list_project_memory` 按需检索」。

### ✅ Batch 2：监控页 `/activity` 变更统计面板（已完成）
- **目标**：让监控页从纯流水日志升级为可统计看板。
- **核心设计**：
  - 后端按当前选中项目聚合总修改次数、总报错次数、以及按修改次数倒序排列的热点文件统计（同一文件总共被改了多少次）。
  - 页面顶部新增可折叠统计条，点击任意文件名即可一键筛选该文件的全部历史 Diff。

### ✅ Batch 3：监控页 `/activity` 输出产物清单与一键定位文件夹（已完成）
- **目标**：AI 生成文档、PPT、图片或改动代码后，能一眼看到全部产物并一键打开本地文件夹查看。
- **核心设计**：
  - 自动汇总去重后的改动文件与常见输出产物（`.pptx` / `.pdf` / `.docx` / `.xlsx` / `.png` / `.html` / `.md` 等）。
  - 新增严格仅限本机同源 POST 的 `/activity/reveal` 路由，校验路径确实出现在历史操作记录中且文件存在后，调用系统原生文件管理器高亮选中该文件（macOS `open -R` / Windows `explorer /select` / Linux `xdg-open`）。

### ✅ Batch 4：密钥隔离与输出自动脱敏（借鉴 Claude Code Network Secrets — 已完成）
- **目标**：让本地命令可以使用 `custom-cli`、`gh`、API Token 等密钥，同时确保明文密钥永远不会泄漏进网页版 AI 对话上下文。
- **核心设计**：
  - 支持可选 `.env.secrets`（默认忽略不入库，权限 `0600`），仅注入给 `run_command` / `start_background_command` 子进程使用。
  - 在 `read_file`、`search_files` 与命令输出回传前，对已注册密钥值执行自动脱敏替换（如 `[REDACTED:KEY_NAME]`）。

### ✅ Batch 5：Windows 跨平台完整兼容（已完成）
- **目标**：让 Windows 用户也能零门槛一键使用 `web-ai-local-mcp`。
- **核心设计**：
  - 新增 `start.bat` 与 `start.ps1` 一键启动脚本，自动检查 Python / `cloudflared` 并复制临时链接到剪贴板。
  - 命令执行与后台进程树终止按平台切换（Windows 下改走 PowerShell 与 `taskkill /F /T /PID`）。
  - `safety.py` 补充拦截 Windows 受保护系统目录与危险删除命令（如 `Remove-Item -Recurse -Force`、`rd /s /q`）。
  - `read_image` 在非 macOS 环境下平滑回退；`run_admin_command` 仅 macOS 暴露。

### ✅ Batch 6：标准 MCP Resources 暴露本地 Skills 与项目规范（已完成于 v1.6.0）
- **目标**：借鉴 Claude Code「MCP Server 直接交付 Skills」思路，兼容更多原生支持 MCP Resources 的客户端。
- **核心设计**：
  - 保留现有 `list_skills` / `read_skill` 工具，同时按标准 MCP Resource URI 暴露全局规范、项目规范与本地 Skills 索引。

### ⏳ Batch 7：标准 MCP Tasks 原生后台任务协议适配（等待上游 SDK 支持）
- **状态**：实测当前安装的 Python `mcp` SDK 尚未提供原生 MCP Tasks 装饰器/协议接口；现有 `start_background_command` / `get_background_job` / `stop_background_job` 闭环已完整可用，待上游 Python `mcp` SDK 正式发布 MCP Tasks 支持后接入。
