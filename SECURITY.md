# Security Policy

## Security Model

`web-ai-local-mcp` bridges remote Streamable HTTP MCP clients (such as Gemini Web and ChatGPT Web Developer Mode) to your local macOS workstation via an on-demand Cloudflare Quick Tunnel (`trycloudflare.com` over HTTP/2).

Built-in safeguards:

1. **On-Demand Execution**: The tunnel and local MCP server only run while the terminal launcher is open. Closing the window immediately terminates both processes.
2. **32-Character Random Path Secret**: The MCP endpoint is mounted at `/mcp/<32-char-random-secret>` (stored locally in `.mcp_secret` with `0600` permissions, ignored by Git). Rotate anytime with `python server.py --rotate-secret`.
3. **Localhost-Only Activity Monitor & Live Permission Lock**: `/activity`, `/activity/events`, `/activity/rename`, `/activity/bg-jobs/stop`, `/activity/reveal`, `/activity/restart`, `/activity/rollback`, and `/activity/permission` strictly reject any request with proxy/Cloudflare headers (`cf-connecting-ip`, `cf-ray`, `x-forwarded-for`, etc.) or non-localhost `Host` headers, returning `403 Forbidden`. State-changing routes additionally enforce `application/json` and same-origin headers; `/activity/reveal` only opens paths verified against recorded activity history, `/activity/rollback` only restores bounded in-memory snapshots with SHA-256 conflict detection, and `/activity/permission` toggles live `full` / `edit` / `readonly` enforcement with blocked-attempt audit logging.
4. **Destructive Command & System Path Guardrails (`safety.py`)**: Blocks privilege escalation (`sudo`/`doas`/`su`), disk formatting (`diskutil erase*`, `mkfs`, `dd`), system power commands, pipe-to-shell downloads, recursive `rm -rf` on root/home/volume/workspace roots, and writes to protected macOS system directories (`/System`, `/Library`, `/usr`, `/etc`, etc.).
5. **Opt-In macOS Native Admin Authorization (`MCP_ALLOW_GUI_SUDO=0` by default)**: Disabled by default. When explicitly enabled on macOS, `run_admin_command` still enforces every destructive guardrail above, displays the full command in a native macOS confirmation dialog (defaulting to Cancel), and delegates credential entry strictly to macOS (`osascript ... with administrator privileges`) so passwords never touch the AI or disk.
6. **Isolated Local Secrets & Automatic Redaction (`.env.secrets`)**: Optional API keys or CLI tokens stored in `.env.secrets` (or `LOCAL_MCP_SECRETS_FILE`, ignored by Git) are injected only into local command subprocesses (blocking system/loader variables such as `PATH`, `DYLD_*`, `LD_*`); direct reads, searches, or writes of `.env.secrets` and `.mcp_secret` (including case variants and hard links) are blocked, and configured secret values (plus `.mcp_secret`, in plain/URL/Base64/JSON-escaped forms, length ≥ 6) are automatically replaced with `[REDACTED:<KEY>]` in tool outputs and activity history. Note: automatic redaction prevents accidental disclosure and is not a substitute for sandboxing against arbitrary malicious shell scripts.
7. **Scoped Git Worktree Isolation & Atomic Batch Edits**: `worktree_manage` strictly validates names (`^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$`), restricts managed worktrees to `<repo_parent>/.web-ai-worktrees/<repo>-<name>` and `swarm/<name>` branches, never deletes arbitrary directories or non-`swarm/` branches, and automatically aborts conflicted merges to keep the primary repository clean. `batch_edit_files` enforces protected-path and secret-file checks up front, acquires file locks in canonical sorted order to prevent deadlocks, validates all edits before writing, and rolls back on mid-batch write errors.

## Best Practices

- Never share or commit your `.mcp_secret`, `.env`, or active `trycloudflare.com` URL.
- Close the launcher window as soon as you finish a coding session.
- Keep your projects under Git so every AI edit is auditable and reversible.

## Reporting a Vulnerability

If you discover a security issue, please open a private security advisory on GitHub rather than posting exploit details publicly.
