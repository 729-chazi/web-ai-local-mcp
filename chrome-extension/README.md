# Web AI Local MCP — Chrome Extension (MV3)

Lightweight Manifest V3 Chrome extension for ordinary `gemini.google.com` chats.

## Why MV3 instead of Tampermonkey + Hidden-Handoff?

- Ordinary page timers (`setInterval` / `setTimeout`) in userscripts get heavily throttled when Chrome tabs are backgrounded or occluded.
- This MV3 extension uses a background Service Worker (`chrome.alarms` + `chrome.scripting`) to inspect and act on your real Chrome Gemini tabs even when minimized or hidden — without spawning a second headless Chrome window that competes for the same conversation.
- Headless Playwright (`scripts/worker/`) stays strictly focused on isolated delegated tasks and AI Studio Web calls.

## Install (3 Steps)

1. Open `chrome://extensions` in Google Chrome.
2. Enable **Developer mode** (top-right toggle).
3. Click **Load unpacked** and select this `chrome-extension/` directory.

## Safety Guarantees

- **Least privilege**: only requests `alarms`, `scripting`, `storage`, `tabs` and is strictly scoped to `https://gemini.google.com/*` plus the local loopback bridge (`http://127.0.0.1:8765/*`, default `MCP_PORT=8765`).
- **Draft protection**: never sends a resume prompt if you have unsent text in the Gemini input box.
- **Sentinel-gated**: only auto-resumes when the latest model response contains `[NEED_MCP_RESUME]`, with per-tab cooldown and max-attempt caps.
- **Dialog-scoped approvals**: auto-approval only clicks visible, enabled confirmation buttons inside modal/tool-approval dialog containers.
