# web-ai-local-mcp

**English** | [简体中文](./README.zh-CN.md)

A lightweight, **zero-domain, zero-OAuth, on-demand** **Streamable HTTP MCP bridge** that lets remote web AI clients (**Gemini Web**, **ChatGPT Web Developer Mode**, etc.) directly read and edit code on your Mac (including external SSDs), load your local Antigravity / agent Skills (`SKILL.md`) and `AGENTS.md` / `GEMINI.md` guides, run async shell commands (`xcodebuild`, `xcrun simctl`, `git`, `swift`), and monitor every change live in a localhost-only diff dashboard.

> **Why this project?**
> Many developers have separate quota pools across local coding IDEs/CLIs and web AI apps. Unlike heavy self-hosted MCP setups that require buying a domain and configuring Cloudflare Zero Trust Access + OAuth callbacks, `web-ai-local-mcp` launches in **10 seconds with zero domain setup** and shuts down cleanly the moment you close the terminal window.

## 🤖 1-Click Setup & Upgrade via Your AI Agent

Don't want to configure anything manually? Copy and paste one of the prompts below into **Antigravity, Claude Code, Codex, or Cursor**:

### Option A — Fresh Install (v3.0.0)

```text
Please install and set up https://github.com/729-chazi/web-ai-local-mcp on my Mac so I can connect Web AI (such as Gemini Web Custom MCP) to my local projects:
1. Check that Python 3.10+ and cloudflared are installed (install cloudflared via Homebrew if missing).
2. Clone the repository to ~/web-ai-local-mcp (or my preferred directory), copy .env.example to .env, and ask me for my project workspace path (supports external drives like /Volumes/MySSD/Projects) to set LOCAL_MCP_WORKSPACE.
3. Keep optional toggles (MCP_REQUIRE_CHANGE_SUMMARY and MCP_ALLOW_GUI_SUDO) disabled unless I ask to enable them.
4. Make start.sh executable and create a double-clickable macOS launcher symlink on my Desktop (e.g. Start-Web-AI-MCP.command) pointing to start.sh.
5. Test launching it and walk me through:
   - pasting the generated https://...trycloudflare.com/mcp/<secret> URL into Gemini Web (+ Custom) and setting permissions to "Always allow";
   - opening http://127.0.0.1:8765/activity in my browser;
   - optionally installing the v1.7.18 Tampermonkey auto-resume & auto-approve script via http://127.0.0.1:8765/scripts/gemini-mcp-auto-resume.user.js and turning on macOS Seatbelt sandbox / Headless Multi-Account Auto-Resume in the /activity Settings panel.
```

### Option B — Upgrade Existing Setup & Enable Multi-Account Headless Auto-Resume

```text
Please upgrade my local web-ai-local-mcp installation to the latest v3.0.0 release and help me enable the new features:
1. Pull the latest main branch (or sync my runtime directory), verify Python dependencies (and `npm ci` for Playwright-core if using the v3.0 worker), and restart the local server cleanly once no delegated AI requests, background jobs, or writes are running.
2. Confirm http://127.0.0.1:8765/activity shows v3.0.0 and load `chrome-extension/` (Manifest V3) via `chrome://extensions` (or keep Tampermonkey v1.7.18 if preferred).
3. Walk me step-by-step through:
   - opening http://127.0.0.1:8765/scripts/gemini-mcp-auto-resume.user.js in EACH Chrome profile window I use for Gemini Web to update Tampermonkey to v1.7.18 (auto-routes by Google email + auto-approves MCP tool permission prompts);
   - logging into each headless watcher account one by one in /activity Settings and pressing Cmd+Q to fully quit each dedicated login Chrome window on macOS;
   - optionally enabling the macOS Seatbelt sandbox toggle and generating a mobile read-only monitor link / QR code in /activity Settings.
```

## Supported Clients

Built on standard **MCP Streamable HTTP** (with a 32-character random path secret), compatible with any remote MCP client that supports a direct HTTPS endpoint without OAuth:

| Client | Status | Notes |
| :--- | :--- | :--- |
| **Gemini Web** (`+ Custom`) | ✅ Tested & Verified | Supports multiple Google accounts and parallel chats; ideal handoff partner for Google Antigravity |
| **ChatGPT Web** (Developer Mode) | ✅ Protocol Compatible | Works with Streamable HTTP + `Authentication: None` |
| **Other Remote Streamable HTTP Clients** | ✅ Protocol Compatible | Any client supporting standard Streamable HTTP MCP URLs |
| **Google AI Studio Web** | ❌ Not Supported Yet | AI Studio web UI does not currently offer custom remote MCP connectors |

## Key Features

- **v2.3.0 Auto-Orchestrator Guardrails (`orchestrator/` + `work_gate`)**: Built-in automated state machine for web models:
  - **Pre-Action**: Read-before-edit enforcement, zero-friction fast track for small single-file edits (<= 15 lines), automatic mechanical checks + free high-thinking AI Studio Web red-team plan challenge (auto-unlocks `EXECUTE` when clean; pauses only on blockers or oversized scope, degrading gracefully on timeout/quota);
  - **In-Flight**: Pre-write hard syntax checks (`.py` / `.json` / `.js` / `.mjs` + optional `MCP_AUTO_VERIFY_CMD`), cross-file sibling radar (prefers local `.codegraph` callers when indexed and smoothly falls back to `git grep`) + `.web-ai-memory` pitfall hints, and anti-thrash auto-revert to `PLAN` on repeated rework or consecutive test failures;
  - **Closing**: Action-scoped one-shot rule reminders, compact uncommitted-code heartbeat status bar, and hard `git commit` gate requiring passing tests and independent review (with audited emergency bypass). All gates are configurable via `.env` (`MCP_ORCHESTRATOR_MODE=auto|warn|off`).
- **Zero-Domain 10-Second Launch (Cloudflare HTTP/2 or Free Permanent Tailscale Funnel)**: Defaults to `cloudflared` Quick Tunnel (`--protocol http2`, preventing QUIC/UDP `530` drops behind proxies/VPNs) with zero account signup, generating a temporary `https://...trycloudflare.com/mcp/<32-char-secret>` URL. Want a **free permanent URL without buying a domain**? Set `MCP_TUNNEL_PROVIDER=tailscale` in `.env` to use foreground `tailscale funnel` (`https://<machine>.<tailnet>.ts.net/mcp/<32-char-secret>`). In both modes, closing the terminal window disconnects immediately.
- **Cross-Drive & External SSD Friendly**: Set `LOCAL_MCP_WORKSPACE` to an external volume (e.g. `/Volumes/MySSD/Projects`) with automatic mount checks on startup, while still allowing cross-drive reads (such as `~/Library/Developer/Xcode/`).
- **Async Commands & Long-Running Background Jobs**:
  - `run_command` executes asynchronously via `asyncio.create_subprocess_exec` (supporting parallel `commands` pools, `background=True` for long builds, and `interactive=True` for stdin jobs) with timeout process-group cleanup so one busy chat never blocks another;
  - `background_job` (`wait`/`list`/`input`/`stop`) handles long builds (`xcodebuild`, `swift test`) without hitting tunnel timeouts or spamming `for/sleep` polling loops.
- **Project-Grouped Live Diff Monitor (`/activity`), One-Click Doctor & Zero-Restart Workspace Hot-Switch**:
  - Strictly restricted to direct localhost requests (`127.0.0.1` / `localhost` / `[::1]`) — any proxied/Cloudflare request receives `403 Forbidden`, unless you explicitly generate a tokenized **Mobile Read-Only** share link / QR code in Settings (strictly read-only, all write/settings/admin routes blocked);
  - Built-in **One-Click Environment Doctor** (deterministic checks for Python/venv, workspace disk space, `.mcp_secret`/`.env` permissions, CLI toolchain, Seatbelt sandbox, concurrency state, and headless watcher) and **Zero-Restart Workspace Hot-Switch** (safely switch `LOCAL_MCP_WORKSPACE` live for the active runtime & hot-restarts when no background jobs or active writes are running, without rotating your tunnel URL or modifying `.env`);
  - Automatically groups events by inferred project/Git repo (including Git worktrees), persists Data Panel layout toggles in `localStorage`, supports 1-click diff rollback, checkpoints, and a live Swarm collaboration board.
- **Zero-Token Delegate Mode & Native CDP `--attach` (introduced in `v2.2.0`, opt-in via `MCP_ENABLE_DELEGATE=1`)**:
  - Lets local coding agents (Claude Code, Antigravity, Cursor) offload heavy test suites, independent code reviews, and screenshot/PDF visual acceptance (`--attach`) to Gemini Web via `scripts/delegate-to-gemini.py` with **0 host tokens spent waiting** and a complete structured JSON report (all findings, with an explicit 256 KiB local resource limit); reviews run in parallel across accounts, the reviewer can read/grep the repo, view repo images, request extra Simulator screenshots and search the full test log over several turns before answering. On AI Studio Web, omit `--explore-rounds` across all delegated modes: there is no fixed total, and new evidence can justify more rounds until the deadline or two consecutive rounds without new evidence. The legacy `--explore-rounds N` argument is still accepted for compatibility, but ignored (including 0); local agents cannot choose a cap by passing it. An intentional local cap can be configured separately as described below. An incomplete review reports `review_complete=false` and `unchecked`; `explore_limit_hit` identifies a guard that stopped it. Known undelivered evidence or unfinished checks cannot be turned green by a final reply. A format-only retry is permitted only before collecting evidence, within the original time budget. Reports are privately and atomically stored with a `report_id`; read them offline with `scripts/delegate-to-gemini.py --report <report_id>`. A resource-limited report marks `report_complete=false`, gives original and omitted counts, and cannot pass. Storage failure or an unchecked item cannot pass either. The activity monitor shows the complete CLI review lifecycle separately from individual request/response events, including final status, elapsed time and known follow-up count. The 512 KiB AI Studio Web input boundary rejects an oversized complete prompt before sending; split the requested scope with `--path` instead of truncating it. Only confirmed unsent/rejected submissions may be retried automatically; an unconfirmed submission is never blindly re-sent.

    **Optional native-agent-style handles:** Add `--start` to a normal delegate command to return an acknowledged local run ID immediately instead of blocking for the verdict. Keep the handle; use `scripts/delegate-to-gemini.py --poll <run_id> --wait-seconds 25` for a bounded, metadata-only wait, or `--poll <run_id>` for a snapshot. Use `--poll-many <run_id> <run_id> --wait-seconds 25` to query 1–8 distinct explicit handles together. With a shared wait budget, it returns all sampled states as soon as one is terminal, unavailable, or a query fails; other jobs keep running. The last sample on wait expiry may be up to one polling interval old. No task is dispatched or cancelled. Omit completed handles for subsequent waits; optional `--cwd` checks every handle against that frozen directory identity. A query exit 0 is not a review verdict. `--poll latest` selects the newest original launch in the current matching working-directory identity; an explicit run ID can reopen that run, with an optional `--cwd` identity check. Once terminal, use `--resume <run_id>` for the full result or `--report <report_id>` for the complete saved report. Start/poll exit 0 means the launch/query succeeded, **not** that a review passed; use the terminal `review_passed` field and the final report. If launch acknowledgement is uncertain, poll the original ID rather than starting another review. For AI Studio Web, exact single-object JSON string/array wrappers are unwrapped locally without another model call. If a later confirmed turn still lacks a valid final report, the CLI can retain its entire redacted original response privately (256 KiB per evidence record, no truncation) and request one format-only correction in the same verified chat within the original time budget. Known findings and unchecked items are not replaced; an uncertain original verdict remains incomplete even after formatting. Read the original evidence using `--report <format-evidence-id>` from the report artifact; fetching it is not a review verdict. Phases and confirmed responses describe observed local progress, not the provider's hidden reasoning. Gemini Web binds the original accepted task using a private authenticated local control token (not part of the review prompt or report). Update both the local server and the CLI; an older server without this token cannot confirm a new request, and the CLI will not repeat creation. It reconnects read-only on transient polling errors (at most three consecutive retries and eight total, within the original wait deadline); it never repeats task creation. Missing tasks, lost permission and mismatched identities stop with an unconfirmed result. Timeout or interruption ends local waiting without a short-ID cancellation mutation; the original task may still run. Cancellation is confirmed only when observing the same task's cancelled state; this does not mean the browser model stopped. Existing default blocking behaviour remains unchanged.

    **Optional manual setting:** leave `~/.gemini-local-mcp/review-round-limit.json` absent (or set `{"round_limit": null}`) for evidence-driven review. A user who intentionally wants a limit may create a private, ordinary file containing only `{"round_limit": 6}` (integer 1–8, or 0 to disable). On POSIX it must be owned by the current account with mode 0600 or stricter. Local agents share that account; this setting is not identity authentication, and agents must never edit it without explicit user direction. An invalid setting blocks the review rather than silently consuming more quota. Results include `explore_policy` and the local metadata-only `delegate-round-audit.jsonl` records requested/effective counts and stop reasons, not prompts or repository contents. Reviews follow your project `AGENTS.md` and any global rule files you list (`examples/CLAUDE_DELEGATE_RULE.md`).
- **Headless Multi-Account Auto-Resume (`v1.5.0` Userscript + Headless Watcher)**:
  - Solves Gemini Web's background-tab pause and automated wakeup reconnects without stealing desktop focus;
  - Tampermonkey `v1.5.0` detects the signed-in Google email in each Chrome profile and automatically routes each chat to its matching headless account (`acct-1`, `acct-2`, ...);
  - Built-in low-memory Chrome flags, CDP media/font blocking, tiered idle polling backoff, and **3-minute idle auto-exit** (0 MB RAM when idle).
  - In the existing three-slot watcher tick, due active delegated reviews go before ordinary observation maintenance; when both remain due, one slot is reserved for ordinary sessions. An early blocked observation consumes its scheduling turn without being marked successfully checked, so another ordinary session can get the next turn. A removed or replaced session is never implicitly registered by a queued poll. Existing backoff, frequency, per-tick bound and in-flight calls are unchanged.
- **macOS Native Seatbelt Sandbox (`sandbox-exec`) & Zero-Noise Post-Edit Hooks**:
  - Toggle macOS `sandbox-exec` directly in `/activity` Settings to block shell writes to `~/.ssh`, `~/.gnupg`, `~/.aws`, shell rc files, and `.git/hooks`;
  - Automatic deterministic `.py` / `.json` syntax validation after edits (zero output when valid) plus once-per-session `.mcp-rules.json` path-scoped reminders.
- **Visual Inspection & Agent Productivity Suite**:
  - Built-in `capture_simulator` (iOS Simulator) and `capture_web_page` (headless Chrome screenshot + console/network errors), plus unified batch read/outline/info (`read_file`), AST symbol-body search (`search_files(mode="symbols")`), atomic batch edit + verify/rollback (`edit_file`), cross-agent project memory, Git worktree management, and session handoff.
- **Automatic Local Skills & Guides Discovery**: `skills` automatically discovers and reads global and project `SKILL.md` files (`~/.gemini/antigravity/skills`, `~/.agents/skills`, etc.) as well as `AGENTS.md` / `GEMINI.md`.
- **Standard MCP `ToolAnnotations`**: Read-only tools explicitly declare `readOnlyHint: true, destructiveHint: false` to minimize unnecessary client permission prompts.
- **Safety Guardrails (`safety.py`)**: Blocks privilege escalation (`sudo`/`doas`/`su`), disk formatting (`diskutil erase*`, `mkfs`, `dd` to disk devices), destructive `rm -rf` on root/home/volume/workspace roots, and writes to protected macOS system directories (case-insensitive on APFS).

## Manual Quick Start (macOS)

### 1. Prerequisites

- Python 3.10+
- [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) (default zero-signup temporary tunnel):
  ```bash
  brew install cloudflared
  ```
- *(Optional)* [Tailscale](https://tailscale.com/download) — if you prefer a **free permanent `https://<machine>.<tailnet>.ts.net` URL** so you never need to re-paste the URL in Gemini Web after restarts, install Tailscale, sign in, enable MagicDNS & HTTPS/Funnel once in your Tailscale admin console, and set `MCP_TUNNEL_PROVIDER=tailscale` in `.env` (`cloudflared` is not required in Tailscale mode).

### 2. Clone & Configure

```bash
git clone https://github.com/729-chazi/web-ai-local-mcp.git
cd web-ai-local-mcp
cp .env.example .env
```

Edit `.env` to point to your workspace:

```env
LOCAL_MCP_WORKSPACE=/path/to/your/projects
MCP_PORT=8765
MCP_REQUIRE_CHANGE_SUMMARY=0
MCP_ALLOW_GUI_SUDO=0
```

### 3. Launch

```bash
chmod +x start.sh
./start.sh
```

> **Tip**: Create a symlink on your Desktop (`ln -s /path/to/web-ai-local-mcp/start.sh ~/Desktop/Start-Web-AI-MCP.command`) for double-click launching (`start.sh` automatically resolves symlinks; do not copy `start.sh` alone without the repo files).

Once running, the script copies `https://xxxx.trycloudflare.com/mcp/<32-char-secret>` to your macOS clipboard and prints your localhost monitor URL `http://127.0.0.1:8765/activity`.

### 4. Connect in Gemini Web

1. Wait **5–10 seconds** after launch so the new `trycloudflare.com` DNS record propagates.
2. Open `gemini.google.com` → **Customization** → **Connected Services** → **`+ Custom`**.
3. Paste the `https://...` URL and confirm (leave OAuth/auth blank — the 32-character secret is in the URL path).
4. **Recommended**: Open the newly connected app's settings and set tool permissions to **Always allow** so you aren't prompted on every read/edit.
5. Open **`http://127.0.0.1:8765/activity`** in your Mac browser to watch live edits and diffs.

## 🚀 Configuring v1.14 New Features

### 1. Multi-Account Headless Auto-Resume (Gemini Web)

Keep long autonomous Gemini Web sessions running even when tabs are in the background or Chrome is hidden:

1. **Install/Update the Tampermonkey Script (`v1.5.0`)**: With `web-ai-local-mcp` running, open `http://127.0.0.1:8765/scripts/gemini-mcp-auto-resume.user.js` in Chrome and click **Install / Update**.
   - *Multi-account note*: Separate Chrome profiles do **not** share Tampermonkey scripts — open that URL once in **each** Chrome profile window you use for Gemini Web, then refresh open Gemini tabs.
2. **Enable & Sign In Once per Account**: Open `http://127.0.0.1:8765/activity` → **Settings** → **Headless Auto-Resume**:
   - Select your first account (`acct-1`), click **Login**, sign into that Google account in the dedicated Chrome window, verify Gemini loads, and press **`Cmd+Q`** on macOS to completely quit that window (clicking the red close button does not quit the macOS process).
   - Switch the dropdown to your second account (`acct-2`), click **Login**, sign into the second Google account, and press **`Cmd+Q`** again.
3. **Zero Manual Switching Afterwards**: `v1.5.0` automatically reads the top-right Google account email on each Gemini tab and routes it to the matching `acct-*` profile. Idle headless Chrome instances automatically exit after 3 minutes to free RAM.

### 2. Mobile Read-Only Monitoring

Open `http://127.0.0.1:8765/activity` → **Settings** → **Mobile Read-Only Link** to generate a tokenized share link or QR code. Opening it on your phone lets you follow live tool calls, diffs, and Swarm progress with all write/control endpoints strictly disabled.

### 3. macOS Seatbelt Sandbox & `.mcp-rules.json`

- **Sandbox**: Toggle **macOS Seatbelt Sandbox** in `/activity` → **Settings** to wrap `run_command` (sync, parallel, and `background=True`) in `sandbox-exec` (protecting `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.kube`, shell profiles, and `.git/hooks`, plus any extra paths in `LOCAL_MCP_EXTRA_PROTECTED_DIRS`).
- **Path-Scoped Rules**: Optionally add a `.mcp-rules.json` file in any project root with `{"rules": [{"id": "ui", "glob": "src/**/*.swift", "note": "Keep UI tokens centralized."}]}`; matching notes are injected at most once per session after edits.

## ⚠️ Important Tips & FAQ

1. **Updating the URL after restarting the terminal (Gemini Web)**
   Gemini Web currently **does not allow editing the URL** of an existing Custom MCP connection. With the default Cloudflare Quick Tunnel, restarting `start.sh` generates a new `trycloudflare.com` URL — **delete the old Custom MCP entry first**, then click **`+ Custom`** to add the new URL (and re-set permissions to **Always allow**). To avoid re-adding on every restart without buying a domain, set `MCP_TUNNEL_PROVIDER=tailscale` in `.env` for a free permanent `*.ts.net` URL (foreground `tailscale funnel` still shuts down immediately when you close the terminal).
2. **"Unable to reach MCP server" right after launch**
   Wait 5–10 seconds and retry. You can also test `https://<your-tunnel>.trycloudflare.com/health` in a browser — if it returns `{"status":"ok",...}`, the tunnel is healthy.
3. **Running multiple chats or multiple Google accounts simultaneously**
   Multiple chats and even multiple Google accounts (in different browser profiles) can share the same running tunnel URL. Work on separate projects in parallel chats and avoid editing the same file or running two `xcodebuild` jobs at the exact same time.
4. **MCP tools temporarily missing in automated wakeup turns after context compaction (Gemini Web)**
   In very long Gemini Web sessions that trigger automatic context compaction, internal automated wakeup turns (such as after a background subagent completes) may temporarily lose custom MCP tool declarations and fail with tool-not-found errors. Sending any regular user message immediately re-syncs the MCP connector (no need to manually `@` mention it). For smooth multi-step autonomous runs, open a fresh chat once a session gets very long and use `project_memory` or `handoff` to carry context over cleanly.

## Exposed MCP Tools (v2.11.0 — 20 Default / 25 Opt-In)

| Tool | Mode | Description |
| :--- | :---: | :--- |
| `inspect_project` | RO | One-shot project orientation: tech stack, Git status/commits, compact tree, rule guides, and Skills/memory/handoff counts |
| `codegraph_explore` | RO | High-density read-only code graph exploration via local `@colbymchenry/codegraph` CLI (definitions, source snippets, call chains, and blast radius in one shot with controlled lazy Git-repo indexing and fallback hints) |
| `check_diagnostics` | RO | Fast read-only compiler & syntax diagnostics without full builds (Swift `swiftc -parse` + cached `sourcekit-lsp`, Python, JSON, JavaScript, TypeScript; auto-discovers Git dirty files on directories) |
| `build_context_pack` | RO | One-shot focused context packer combining codegraph overview, upstream callers, and exact AST/outline symbol slices within `max_bytes` (also registers packed ranges for Read-Before-Edit) |
| `run_readonly_script` | RO | Isolated read-only Python Code Mode sandbox (`pydantic-monty`) exposing whitelisted read-only host helpers (`list_files`, `read_text`, `search_text`, `file_outline`, `codegraph`) for multi-step cross-file audits in 1 turn |
| `list_files` | RO | List files and folders (cross-drive supported) |
| `read_file` | RO | Unified file reader: single or batch `files` (up to 10 with 96 KB default water-filling budget), session duplicate-read dedup (`force=True` to bypass), `symbol` direct read, negative `start_line` tail read, `mode="outline"`, and `mode="info"` |
| `search_files` | RO | Unified search: single or batch `queries` (up to 8 concurrent), `mode="matches"` (with `context_lines`), `mode="files"`, and `mode="symbols"` (directly reads enclosing AST symbol bodies) |
| `write_file` | RW | Create or overwrite a UTF-8 text file (auto-creates parent directories, records diff & rollback snapshot) |
| `edit_file` | RW | Unified atomic editor: single replace or batch `edits` (up to 16 across files, optional top-level default `path`), plus optional `verify_command` + `rollback_on_verify_fail=True` |
| `run_command` | RW | Async local shell execution: single command, parallel `commands` pool (up to 6), `background=True` / `interactive=True` long-running jobs, `output_mode="auto"` (spill-redacted digest), and optional macOS Seatbelt sandbox |
| `background_job` | RW | Unified background-job monitor & controller: `action="wait"` (list all if empty, `timeout_seconds=0` snapshot, or long-poll 1–6 jobs), `"list"`, `"stop"`, or `"input"` |
| `read_image` | RO | Read local images (PNG/JPG/WebP/GIF) as standard MCP `ImageContent` with macOS `sips` resizing; supports `question` + `LOCAL_MCP_VISION_CMD` hook for text-only clients |
| `capture_simulator` | RO | Capture a booted macOS iOS Simulator screenshot (with optional vision inspection) |
| `capture_web_page` | RO | Capture a headless Chrome web page screenshot and collect console/network errors in one call |
| `ask_local_ai` | RO | Ask a local multimodal AI to inspect screenshots, images, PDFs, or text files (`prompt`+`files` or batch `tasks`) via `LOCAL_MCP_EXTERNAL_AI_CMD` or built-in headless AI Studio Web |
| `skills` | RO | Discover (`name=""`) or read (`name="..."`) local/project `SKILL.md` skills and `AGENTS.md`/`CLAUDE.md`/`GEMINI.md` |
| `project_memory` | RW | Unified cross-agent project memory manager (`.web-ai-memory/`): `action="list"`, `"read"` (by `memory_id`), or `"save"` |
| `handoff` | RW | Unified cross-window/cross-account session handoff: `action="load"`, `"list"`, `"recent"` (`HANDOFF.md` + git), `"save"`, or `"clear"` |
| `work_gate` | RW | Auto-Orchestrator plan/review/commit guardrail state machine (`status`, `submit_plan`, `approve_plan`, `mark_review`, `bypass_commit`, `reset`) |
| `worktree_manage` *(opt-in)* | RW | Only exposed when `MCP_ENABLE_WORKTREE=1` or `MCP_ENABLE_SWARM_TOOLS=1`; manages isolated Git worktrees |
| `swarm` *(opt-in)* | RW | Only exposed when `MCP_ENABLE_SWARM=1` or `MCP_ENABLE_SWARM_TOOLS=1`; shared multi-agent board rendered live in `/activity` |
| `run_admin_command` *(opt-in)* | RW | Only exposed when `MCP_ALLOW_GUI_SUDO=1`; runs macOS admin commands via native confirmation + password/Touch ID dialog |
| `get_pending_task` *(opt-in)* | RO | Only exposed when `MCP_ENABLE_DELEGATE=1`; claims the next delegated task from local agents |
| `report_task_done` *(opt-in)* | RW | Only exposed when `MCP_ENABLE_DELEGATE=1`; submits the structured completion report for a claimed delegated task |

## Universal Use Cases (Not Just Coding!)

Because `web-ai-local-mcp` gives Web AI safe access to your local filesystem, skills, images, and installed CLIs, you can use it for:
- **Software Development**: Edit code on internal or external SSDs, run tests/builds in the background, and visually inspect simulator or browser screenshots via `read_image`.
- **Local Document & Presentation Creation**: Ask Web AI to generate `.pptx`, `.docx`, `.xlsx`, or `.pdf` files directly inside your local folder using Python/Node scripts and your own local templates/skills.
- **Driving Any Logged-In Local CLI**: Let Web AI invoke CLIs already authenticated on your Mac (such as `lark-cli` / Feishu docs, `gh` for GitHub, `obsidian`, etc.) without exposing API tokens to the web chat.

## Optional Toggles (Off by Default)

- **`MCP_REQUIRE_CHANGE_SUMMARY=1`** (or `--require-change-summary`): Instructs the AI to append a concise list of modified files at the end of every reply.
- **`MCP_ALLOW_GUI_SUDO=1`** (or `--allow-gui-sudo`, macOS only): Exposes `run_admin_command`, which shows a full-command native macOS confirmation dialog (defaulting to Cancel) followed by macOS's native password/Touch ID prompt. Passwords never touch the AI or disk, and all destructive guardrails remain enforced.
- **`LOCAL_MCP_VISION_CMD`** (specifically built for clients like **Gemini Web** that strip MCP `ImageContent` image blocks): Plug in any local vision CLI (such as a headless browser bridge, Ollama/MLX VLM, or API script) using `{image}` and optional `{prompt}` placeholders. When configured, `read_image(path, question=...)` safely runs the CLI (`shell=False`) and embeds the visual inspection report directly in `TextContent`, so Gemini Web can still inspect simulator/app screenshots automatically.

## Security & Intended Scope

> **⚠️ Important Positioning — Temporary On-Demand Tunnel Only**
> `web-ai-local-mcp` is designed **strictly as an on-demand temporary tunnel for personal development sessions**. It is **NOT intended to be left running 24/7 on the public internet**.
> - **Always close the terminal window immediately when you finish working** so both the local server and Cloudflare Quick Tunnel shut down completely.
> - **Never share or screenshot your active `trycloudflare.com/mcp/<secret>` URL** — anyone with the live URL can invoke the exposed tools until you close the window.
> - If you need an always-on, long-running public endpoint, use a solution with full OAuth / Cloudflare Zero Trust Access authentication instead.

See [SECURITY.md](./SECURITY.md) for the full security model. You can rotate your 32-character secret anytime with:

```bash
.venv/bin/python server.py --rotate-secret
```

## Known Limitations

To keep expectations realistic, here is what `web-ai-local-mcp` **cannot do** and the practical pitfalls you may hit:

1. **No interactive TTY / TUI / stdin prompts**: Commands run in non-interactive subprocesses without a PTY. You cannot run `vim`, `htop`, interactive `ssh`, or CLIs that pause for `y/N` or password prompts—pass non-interactive flags (`-y`, `--yes`, `--non-interactive`) instead.
2. **Gemini Web strips MCP `ImageContent` image blocks natively**: Although `read_image` returns standard MCP `ImageContent`, Gemini Web's Custom MCP client currently drops image blocks and only delivers text to the model. **Workaround**: either paste/upload screenshots manually in chat, or configure the optional **`LOCAL_MCP_VISION_CMD`** local vision bridge in `.env` (specifically designed for this limitation) so `read_image(path, question=...)` returns a structured visual inspection text report automatically (clients that natively support MCP `ImageContent`, such as Claude Desktop/Code, can view images directly without configuring a bridge).
3. **Not a GUI / mouse / keyboard automation tool**: It cannot click UI elements, solve CAPTCHAs, or drive desktop windows directly. Automated app/device testing must be driven via CLI toolchains (`xcodebuild`, `xcrun devicectl`, `xcrun simctl`, Playwright, etc.) that emit structured text or JSON logs.
4. **Web timeouts, output caps, and concurrency limits**: Synchronous `run_command` calls default to a 120s timeout—long builds/tests must use `run_command(background=True)` + `background_job(action="wait", ...)` (capped at 10 concurrent running jobs). File reads and command outputs are truncated for context safety and are not meant for dumping tens of megabytes of raw logs.
5. **Ephemeral URL on every restart (not for 24/7 hosting)**: Cloudflare Quick Tunnel assigns a fresh random `trycloudflare.com` URL on every launch. Because Gemini Web does not allow editing an existing Custom MCP URL, you must delete the old entry and re-add the new URL after each restart. There is no OAuth layer, so do not leave it running unattended 24/7.
6. **Gemini Web context-compaction edge case**: In very long Gemini Web chats that trigger automatic context compaction, internal automated wakeup turns (e.g. after a subagent completes) may temporarily lose custom MCP tool declarations until you send a regular message or start a fresh chat.
7. **Text-only file editing & protected paths**: `read_file`, `edit_file`, and `write_file` handle UTF-8 text files only (binary formats like PDF/DOCX/PPTX/images require running local scripts via `run_command`). Built-in guardrails block modifying protected OS directories, `.env.secrets`, `.mcp_secret`, and destructive shell commands.
8. **Platform differences**: Windows supports file tools, PowerShell execution, process-tree cleanup, secrets isolation, and `/activity` Explorer reveal, but `run_admin_command` (native GUI elevation prompt) and `read_image`'s `sips` auto-resizing are macOS-only.
9. **No native MCP Tasks protocol yet**: The upstream Python `mcp` SDK does not yet expose native MCP Tasks decorators; async jobs currently rely on `run_command(background=True)` and `background_job`.

## License

[MITNC-1.1](./LICENSE)
