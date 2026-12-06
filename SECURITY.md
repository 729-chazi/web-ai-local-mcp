# Security Policy

## Security Model

`web-ai-local-mcp` bridges remote Streamable HTTP MCP clients (such as Gemini Web and ChatGPT Web Developer Mode) to your local macOS workstation via an on-demand Cloudflare Quick Tunnel (`trycloudflare.com` over HTTP/2).

Built-in safeguards:

1. **On-Demand Execution**: The tunnel and local MCP server only run while the terminal launcher is open. Closing the window immediately terminates both processes.
2. **32-Character Random Path Secret**: The MCP endpoint is mounted at `/mcp/<32-char-random-secret>` (stored locally in `.mcp_secret` with `0600` permissions, ignored by Git). Rotate anytime with `python server.py --rotate-secret`.
3. **Localhost-Only Activity Monitor**: `/activity`, `/activity/events`, `/activity/rename`, `/activity/bg-jobs/stop`, and `/activity/reveal` strictly reject any request with proxy/Cloudflare headers (`cf-connecting-ip`, `cf-ray`, `x-forwarded-for`, etc.) or non-localhost `Host` headers, returning `403 Forbidden`. State-changing routes (`/activity/rename`, `/activity/bg-jobs/stop`, and `/activity/reveal`) additionally enforce `application/json` and same-origin headers; `/activity/reveal` only opens paths verified against recorded activity history.
4. **Destructive Command & System Path Guardrails (`safety.py`)**: Blocks privilege escalation (`sudo`/`doas`/`su`), disk formatting (`diskutil erase*`, `mkfs`, `dd`), system power commands, pipe-to-shell downloads, recursive `rm -rf` on root/home/volume/workspace roots, and writes to protected macOS system directories (`/System`, `/Library`, `/usr`, `/etc`, etc.).
5. **Opt-In macOS Native Admin Authorization (`MCP_ALLOW_GUI_SUDO=0` by default)**: Disabled by default. When explicitly enabled on macOS, `run_admin_command` still enforces every destructive guardrail above, displays the full command in a native macOS confirmation dialog (defaulting to Cancel), and delegates credential entry strictly to macOS (`osascript ... with administrator privileges`) so passwords never touch the AI or disk.

## Best Practices

- Never share or commit your `.mcp_secret`, `.env`, or active `trycloudflare.com` URL.
- Close the launcher window as soon as you finish a coding session.
- Keep your projects under Git so every AI edit is auditable and reversible.

## Reporting a Vulnerability

If you discover a security issue, please open a private security advisory on GitHub rather than posting exploit details publicly.
