# web-ai-local-mcp

**English** | [简体中文](./README.zh-CN.md)

A lightweight, **zero-domain, zero-OAuth, on-demand** **Streamable HTTP MCP bridge** that lets remote web AI clients (**Gemini Web**, **ChatGPT Web Developer Mode**, etc.) directly read and edit code on your Mac (including external SSDs), load your local Antigravity / agent Skills (`SKILL.md`) and `AGENTS.md` / `GEMINI.md` guides, run async shell commands (`xcodebuild`, `xcrun simctl`, `git`, `swift`), and monitor every change live in a localhost-only diff dashboard.

> **Why this project?**
> Many developers have separate quota pools across local coding IDEs/CLIs and web AI apps. Unlike heavy self-hosted MCP setups that require buying a domain and configuring Cloudflare Zero Trust Access + OAuth callbacks, `web-ai-local-mcp` launches in **10 seconds with zero domain setup** and shuts down cleanly the moment you close the terminal window.

## 🤖 1-Click Setup & Upgrade via Your AI Agent

Don't want to configure anything manually? Copy and paste one of the prompts below into **Antigravity, Claude Code, Codex, or Cursor**:

### Option A — Fresh Install (v1.17.0)

```text
Please install and set up https://github.com/729-chazi/web-ai-local-mcp on my Mac so I can connect Web AI (such as Gemini Web Custom MCP) to my local projects:
1. Check that Python 3.10+ and cloudflared are installed (install cloudflared via Homebrew if missing).
2. Clone the repository to ~/web-ai-local-mcp (or my preferred directory), copy .env.example to .env, and ask me for my project workspace path (supports external drives like /Volumes/MySSD/Projects) to set LOCAL_MCP_WORKSPACE.
3. Keep optional toggles (MCP_REQUIRE_CHANGE_SUMMARY and MCP_ALLOW_GUI_SUDO) disabled unless I ask to enable them.
4. Make start.sh executable and create a double-clickable macOS launcher symlink on my Desktop (e.g. Start-Web-AI-MCP.command) pointing to start.sh.
5. Test launching it and walk me through:
   - pasting the generated https://...trycloudflare.com/mcp/<secret> URL into Gemini Web (+ Custom) and setting permissions to "Always allow";
   - opening http://127.0.0.1:8765/activity in my browser;
   - optionally installing the v1.5.1 Tampermonkey auto-resume script via http://127.0.0.1:8765/scripts/gemini-mcp-auto-resume.user.js and turning on macOS Seatbelt sandbox / Headless Multi-Account Auto-Resume in the /activity Settings panel.
```

### Option B — Upgrade Existing Setup & Enable Multi-Account Headless Auto-Resume

```text
Please upgrade my local web-ai-local-mcp installation to the latest v1.17.0 release and help me enable the new features:
1. Pull the latest main branch (or sync my runtime directory), verify Python dependencies, and restart the local server cleanly once no background jobs are running.
2. Confirm http://127.0.0.1:8765/activity shows v1.17.0 and http://127.0.0.1:8765/scripts/gemini-mcp-auto-resume.user.js serves v1.5.1.
3. Walk me step-by-step through:
   - opening http://127.0.0.1:8765/scripts/gemini-mcp-auto-resume.user.js in EACH Chrome profile window I use for Gemini Web to update Tampermonkey to v1.5.1 (so each chat auto-routes by Google email);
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

- **Zero-Domain 10-Second Launch (Forced HTTP/2)**: Uses `cloudflared` Quick Tunnel with `--protocol http2` by default (preventing QUIC/UDP `530` drops behind proxies/VPNs), generating a temporary `https://...trycloudflare.com/mcp/<32-char-secret>` URL. Close the terminal window to disconnect immediately.
- **Cross-Drive & External SSD Friendly**: Set `LOCAL_MCP_WORKSPACE` to an external volume (e.g. `/Volumes/MySSD/Projects`) with automatic mount checks on startup, while still allowing cross-drive reads (such as `~/Library/Developer/Xcode/`).
- **Async Commands & Long-Running Background Jobs**:
  - `run_command` executes asynchronously via `asyncio.create_subprocess_exec` with timeout process-group cleanup so one busy chat never blocks another;
  - `start_background_command` + read-only `get_background_job` handle long builds (`xcodebuild`, `swift test`) without hitting tunnel timeouts or spamming `for/sleep` polling loops.
- **Project-Grouped Live Diff Monitor (`/activity`) & Mobile Read-Only View**:
  - Strictly restricted to direct localhost requests (`127.0.0.1` / `localhost` / `[::1]`) — any proxied/Cloudflare request receives `403 Forbidden`, unless you explicitly generate a tokenized **Mobile Read-Only** share link / QR code in Settings (strictly read-only, all write/settings/admin routes blocked);
  - Automatically groups events by inferred project/Git repo (including Git worktrees), persists Data Panel layout toggles in `localStorage`, supports 1-click diff rollback, checkpoints, and a live Swarm collaboration board.
- **Headless Multi-Account Auto-Resume (`v1.5.0` Userscript + Headless Watcher)**:
  - Solves Gemini Web's background-tab pause and automated wakeup reconnects without stealing desktop focus;
  - Tampermonkey `v1.5.0` detects the signed-in Google email in each Chrome profile and automatically routes each chat to its matching headless account (`acct-1`, `acct-2`, ...);
  - Built-in low-memory Chrome flags, CDP media/font blocking, tiered idle polling backoff, and **3-minute idle auto-exit** (0 MB RAM when idle).
- **macOS Native Seatbelt Sandbox (`sandbox-exec`) & Zero-Noise Post-Edit Hooks**:
  - Toggle macOS `sandbox-exec` directly in `/activity` Settings to block shell writes to `~/.ssh`, `~/.gnupg`, `~/.aws`, shell rc files, and `.git/hooks`;
  - Automatic deterministic `.py` / `.json` syntax validation after edits (zero output when valid) plus once-per-session `.mcp-rules.json` path-scoped reminders.
- **Visual Inspection & Agent Productivity Suite**:
  - Built-in `capture_simulator` (iOS Simulator) and `capture_web_page` (headless Chrome screenshot + console/network errors), plus batch read/search/edit, symbol outlines (`get_file_outline`), cross-agent project memory, Git worktree management, and session handoff.
- **Automatic Local Skills & Guides Discovery**: `list_skills` and `read_skill` automatically discover global and project `SKILL.md` files (`~/.gemini/antigravity/skills`, `~/.agents/skills`, etc.) as well as `AGENTS.md` / `GEMINI.md`.
- **Standard MCP `ToolAnnotations`**: Read-only tools explicitly declare `readOnlyHint: true, destructiveHint: false` to minimize unnecessary client permission prompts.
- **Safety Guardrails (`safety.py`)**: Blocks privilege escalation (`sudo`/`doas`/`su`), disk formatting (`diskutil erase*`, `mkfs`, `dd` to disk devices), destructive `rm -rf` on root/home/volume/workspace roots, and writes to protected macOS system directories (case-insensitive on APFS).

## Manual Quick Start (macOS)

### 1. Prerequisites

- Python 3.10+
- [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/):
  ```bash
  brew install cloudflared
  ```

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

- **Sandbox**: Toggle **macOS Seatbelt Sandbox** in `/activity` → **Settings** to wrap `run_command` / `start_background_command` in `sandbox-exec` (protecting `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.kube`, shell profiles, and `.git/hooks`).
- **Path-Scoped Rules**: Optionally add a `.mcp-rules.json` file in any project root with `{"rules": [{"id": "ui", "glob": "src/**/*.swift", "note": "Keep UI tokens centralized."}]}`; matching notes are injected at most once per session after edits.

## ⚠️ Important Tips & FAQ

1. **Updating the URL after restarting the terminal (Gemini Web)**
   Gemini Web currently **does not allow editing the URL** of an existing Custom MCP connection. Whenever you restart `start.sh` and get a new `trycloudflare.com` URL, **delete the old Custom MCP entry first**, then click **`+ Custom`** to add the new URL (and re-set permissions to **Always allow**).
2. **"Unable to reach MCP server" right after launch**
   Wait 5–10 seconds and retry. You can also test `https://<your-tunnel>.trycloudflare.com/health` in a browser — if it returns `{"status":"ok",...}`, the tunnel is healthy.
3. **Running multiple chats or multiple Google accounts simultaneously**
   Multiple chats and even multiple Google accounts (in different browser profiles) can share the same running tunnel URL. Work on separate projects in parallel chats and avoid editing the same file or running two `xcodebuild` jobs at the exact same time.
4. **MCP tools temporarily missing in automated wakeup turns after context compaction (Gemini Web)**
   In very long Gemini Web sessions that trigger automatic context compaction, internal automated wakeup turns (such as after a background subagent completes) may temporarily lose custom MCP tool declarations and fail with tool-not-found errors. Sending any regular user message immediately re-syncs the MCP connector (no need to manually `@` mention it). For smooth multi-step autonomous runs, open a fresh chat once a session gets very long and use `list_project_memory` or `get_recent_handoff` to carry context over cleanly.

## Exposed MCP Tools

| Tool | Description |
| :--- | :--- |
| `list_files` / `get_file_info` | List files/folders and inspect file size, line count, encoding, and newline style (read-only, cross-drive supported) |
| `read_file` / `batch_read_files` | Read single or up to 6 text files / line ranges in one call, including negative `start_line` tail reads (read-only) |
| `get_file_outline` | Zero-dependency symbol/heading outline with line ranges for Python, Swift, TS/JS, Go, Rust, and Markdown (read-only) |
| `inspect_project` | One-shot project orientation: tech stack, Git status/commits, compact tree, and discovered rule guides (read-only) |
| `read_image` | Read local images (PNG/JPG/WebP/GIF) and return standard MCP `ImageContent` with automatic macOS `sips` resizing (read-only). Supports an optional `question` parameter + `LOCAL_MCP_VISION_CMD` hook in `.env` so clients that strip MCP `ImageContent` (such as Gemini Web) can still receive a full visual inspection report in `TextContent`. |
| `capture_simulator` / `capture_web_page` | Capture macOS iOS Simulator screenshots or headless Chrome web page screenshots + console/network errors in one call |
| `ask_local_ai` | Ask a local multimodal AI to inspect local screenshots, images, PDFs, or text files (`prompt`+`files` or batch `tasks`), defaulting to free Google AI Studio Web quota via `external-ai-cli` (zero API spend) with optional `api` backend |
| `search_files` / `batch_search_files` | Single or up to 8 concurrent text/regex searches across files (read-only) |
| `write_file` / `edit_file` / `batch_edit_files` | Create, replace, or atomically apply up to 8 cross-file edits with rollback snapshots, diffs, and post-edit syntax/rule hooks |
| `run_command` / `send_job_input` | Async local shell execution (optional macOS Seatbelt sandbox) and stdin forwarding for interactive background jobs |
| `start_background_command` / `get_background_job` / `list_background_jobs` / `stop_background_job` | Launch, inspect, list, and cleanly terminate long-running builds/tests (`xcodebuild`, `swift test`) without tunnel timeouts |
| `list_skills` / `read_skill` | On-demand discovery and reading of local/project `SKILL.md` skills and `AGENTS.md`/`CLAUDE.md`/`GEMINI.md` (read-only) |
| `list_project_memory` / `read_project_memory` / `save_project_memory` | Cross-agent project memory discovery and structured memory card storage under `.web-ai-memory/` |
| `swarm_board` / `worktree_manage` | Shared multi-agent task/message board rendered live in `/activity` and isolated Git worktree management |
| `get_recent_handoff` / `session_handoff` | Read universal handoff context and save/load/list cross-account or cross-window session snapshots |
| `run_admin_command` *(opt-in)* | Only exposed when `MCP_ALLOW_GUI_SUDO=1`; runs macOS admin commands via native confirmation + password/Touch ID dialog |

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
4. **Web timeouts, output caps, and concurrency limits**: Synchronous `run_command` calls default to a 120s timeout—long builds/tests must use `start_background_command` + `get_background_job` (capped at 10 concurrent running jobs). File reads and command outputs are truncated for context safety and are not meant for dumping tens of megabytes of raw logs.
5. **Ephemeral URL on every restart (not for 24/7 hosting)**: Cloudflare Quick Tunnel assigns a fresh random `trycloudflare.com` URL on every launch. Because Gemini Web does not allow editing an existing Custom MCP URL, you must delete the old entry and re-add the new URL after each restart. There is no OAuth layer, so do not leave it running unattended 24/7.
6. **Gemini Web context-compaction edge case**: In very long Gemini Web chats that trigger automatic context compaction, internal automated wakeup turns (e.g. after a subagent completes) may temporarily lose custom MCP tool declarations until you send a regular message or start a fresh chat.
7. **Text-only file editing & protected paths**: `read_file`, `edit_file`, and `write_file` handle UTF-8 text files only (binary formats like PDF/DOCX/PPTX/images require running local scripts via `run_command`). Built-in guardrails block modifying protected OS directories, `.env.secrets`, `.mcp_secret`, and destructive shell commands.
8. **Platform differences**: Windows supports file tools, PowerShell execution, process-tree cleanup, secrets isolation, and `/activity` Explorer reveal, but `run_admin_command` (native GUI elevation prompt) and `read_image`'s `sips` auto-resizing are macOS-only.
9. **No native MCP Tasks protocol yet**: The upstream Python `mcp` SDK does not yet expose native MCP Tasks decorators; async jobs currently rely on the `start_background_command` / `get_background_job` / `stop_background_job` tool trio.

## License

[MIT](./LICENSE)
