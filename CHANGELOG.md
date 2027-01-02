# Changelog

All notable changes to `web-ai-local-mcp` are documented in this file.

## [v3.0.0] - 2027-01-02

### Added
- **Playwright-core browser automation worker & persistent pool (`scripts/worker/playwright-worker.mjs`, `scripts/worker/browser-pool.mjs`, `scripts/worker/aistudio-pw.mjs`, `scripts/worker/gemini-pw.mjs`, `package.json`, `tests/test_v3_m2_playwright_worker.py`).** Replaced fragile raw-CDP page control with a structured Playwright-core NDJSON worker (`MCP_WORKER_ENGINE=playwright`, with legacy fallback), featuring per-account persistent Chrome profiles, bounded idle eviction, isolated delegate tabs, strict attachment validation, post-submit HTTP error isolation, and multi-turn AI Studio Web sessions.
- **Chrome Manifest V3 extension (`chrome-extension/`, `tests/test_v3_m3_chrome_extension.py`).** Added a zero-dependency MV3 Chrome extension (`alarms`, `scripting`, `storage`, `tabs`) for background/minimized Gemini Web auto-resume, dialog-scoped MCP tool auto-approval, model locking, auto-`@` mention injection, and one-click new-window handoff without page-timer throttling.
- **Unified SQLite WAL state store (`mcp_server/state_db.py`, `mcp_server/soft_cooldown.py`, `interactive_handoff.py`, `tests/test_v3_m1_state_db.py`).** Consolidated `soft_cooldown` and `interactive_handoff` persistence onto an atomic `0o600` SQLite WAL key-value store with idempotent legacy JSON migration, per-key atomic updates (preventing cross-process clobbering), and `NaN`/`Infinity` corruption protection.
- **Modular POSIX shell parser (`orchestrator/shell_parser.py`, `orchestrator/guard.py`).** Extracted the shell tokenizer, redirection/heredoc/command-substitution parser, and commit/test-runner gate detectors out of `orchestrator/guard.py` into a dedicated module, adding coverage for `env -S` / `--split-string` and POSIX ANSI-C (`$'...'`) / locale (`$"..."`) quoting.

### Fixed
- **AI Studio model selection & transient error resilience (`scripts/worker/aistudio-pw.mjs`, `headless_resume.py`, `tests/test_v3_m2_playwright_worker.py`, `tests/test_v2_2_5_reliability.py`).** Fixed AI Studio model carousel option clicking (`ms-model-carousel-row button.content-button` / `.model-title` with DOM fallback), classified `connection interrupted` banners as transient `generation_service_unavailable`, added soft-cooldown demotion (`threshold=2`) for repeated `model_not_set`/`auth_required`/`media_terms_required` failures, and guarded against pre-submit HTTP errors or active generation states falsely triggering double-send retries.
- **Worker lifecycle, process hygiene & MV3 race hardening (`scripts/worker/playwright-worker.mjs`, `scripts/worker/browser-pool.mjs`, `chrome-extension/content.js`, `chrome-extension/background.js`, `headless_resume.py`).** Added `stdout` `EPIPE` graceful shutdown, bounded `closeAll()` launch wait, strict PID check before removing stale `SingletonLock` files, per-PID `O_EXCL | O_NOFOLLOW` temp files for quota/watcher persistence, `submitResumePrompt` mutual exclusion with `isAutoMentionSending`, `MCP_RESET_BACKOFF` timestamp preservation across scans, and orphan `MutationObserver` cleanup on extension reload.
- **Offline sandbox test coverage & environment docs (`tests/run-offline-tests.py`, `.env.example`, `.gitignore`).** Updated the sandboxed offline test whitelist to include all v2.9–v3.0 modules, DOM fixtures, and v3 test suites, documented new v3 environment variables in `.env.example`, and added SQLite/codegraph ignore patterns to `.gitignore`.

## [v2.11.0] - 2026-12-27

### Added
- **Zero-PII tool latency/error metrics & shared auth helpers (`mcp_server/tool_metrics.py`, `mcp_server/auth_utils.py`, `server.py`, `task_bus.py`).** Exposed bounded per-tool call/error/p95 latency counters on `/health` (`tools`), consolidated constant-time secret comparison in `auth_utils.py`, and made `task_bus` report persistence lock-free outside `_LOCK`.
- **Enhanced runtime & tunnel diagnostics (`mcp_server/doctor.py`, `server.py`, `tests/test_v2_10_batch2_doctor.py`).** Added `tunnel_config`, `runtime_sync`, and loopback-only `chrome_cdp` checks to `doctor` so misconfigured tunnels, stale runtime mirrors, or local CDP issues surface immediately.
- **Lock-free zero-PII task-bus snapshots (`delegate_records.py`, `task_bus.py`, `tests/test_v2_10_batch3_task_bus_snapshot.py`).** Added public `write_json_record` / `read_json_record` helpers and atomic zero-PII `task_bus` snapshot persistence with read-only `load_persisted_task_snapshots()`.
- **Modular MCP authentication package (`mcp_server/auth.py`, `server.py`).** Extracted Bearer/read-only path authentication middleware and helpers out of `server.py` into `mcp_server/auth.py` with full backward-compatible re-exports.

### Fixed
- **Ordinary Gemini chat headless resume handoff when Chrome is hidden, occluded, or unfocused (`scripts/gemini-mcp-auto-resume.user.js` v1.7.18, `headless_resume.py`, `tests/test_v2_10_headless_hidden_handoff.py`).** Replaced `!document.hidden`-only foreground detection with `isPageForegroundActive()` (`!document.hidden && document.hasFocus()`), added debounced `window.blur` (`2500ms`) / `focus` foreground ownership handoff so macOS occluded/unfocused Chrome tabs no longer renew `foreground_visible_until` indefinitely, preserved composer draft protection via `hasOrdinaryComposerDraft()` (preventing headless from sending over unsent local drafts), and reset `idle_streak = 0` alongside `next_poll_at = 0.0` on foreground-to-background transition so freshly hidden chats enter warm polling instead of 240s long backoff.

## [v2.10.0] - 2026-12-27

### Added
- **Composable toolsets & fail-closed read-only mode (`mcp_server/toolsets.py`, `server.py`, `.env.example`, `tests/test_v2_9_toolsets.py`).** Set `MCP_TOOLSETS` (e.g. `core,code,exec`) or `MCP_READONLY=1` to physically exclude mutating/exec tools from the MCP server schema before exposure, failing closed on unknown or typoed toolset names.
- **Bearer / read-only MCP auth & macOS Seatbelt workspace sandbox (`server.py`, `sandbox_mac.py`, `.env.example`, `tests/test_v2_9_auth_and_sandbox.py`).** Added optional `MCP_READONLY_SECRET` read-only Bearer/path authentication and workspace-scoped Seatbelt sandbox enforcement for local command execution.
- **Strict symbol-scoped `edit_file` & TTL persistent soft cooldown (`server.py`, `mcp_server/soft_cooldown.py`, `tests/test_v2_9_symbol_edit_and_cooldown.py`).** `edit_file` supports strict `symbol` scoping (or whole-symbol replacement when `old_text` is empty), and transient account rate-limits persist across restarts with bounded TTL.
- **Delegate observability, layered timeouts & caller lease orphan reconciliation (`activity_monitor.py`, `task_bus.py`, `server.py`, `headless_resume.py`, `scripts/delegate-to-gemini.py`, `tests/test_v2_9_delegate_wait_ended.py`, `tests/test_v2_9_observability_batch1.py`, `tests/test_v2_9_observability_batch2.py`, `tests/test_v2_9_observability_batch3.py`).** Added token-bound `POST /activity/delegate/tasks/{task_id}/wait-ended`, zero-PII `/health` `delegate` aggregate summary, top-level `task_id`/`run_id` correlation IDs in `activity.jsonl` (`0o600` append), monotonic bus timing with `active_waiters` refcounting, Temporal-style `Schedule-To-Start` stalled alerts (`MCP_DELEGATE_SCHEDULE_TO_START_S`) + 45m `Start-To-Close` retirement, and Kubernetes-style caller lease orphan reconciliation (`MCP_DELEGATE_LEASE_GRACE_S`) that frees `MAX_TASKS = 50` slots without killing active waiters or legacy tasks.
- **CDP AXTree semantic locator fallback & modular worker helpers (`scripts/worker/axtree.mjs`, `scripts/worker/cdp-client.mjs`, `scripts/headless-resume-worker.mjs`).** Extracted `CdpClient` and `SoftCooldownStore` into dedicated modules and added AXTree semantic fallback for Gemini Web model picker and stop button detection.
- **Controlled subdirectory runtime sync & GitHub Actions CI (`mcp_server/runtime_sync.py`, `pyproject.toml`, `.github/workflows/ci.yml`, `tests/test_v2_9_dom_replay.py`).** Added `RUNTIME_SYNC_DIR_RULES` for `mcp_server/*.py`, `orchestrator/*.py`, and `scripts/worker/*.mjs`, dynamic pre-restart `py_compile` checks, `pyproject.toml` packaging, DOM replay fixtures, and GitHub Actions CI.

### Fixed
- **Background/occluded Chrome MCP permission dialog auto-click (`scripts/gemini-mcp-auto-resume.user.js` v1.7.17, `scripts/headless-resume-worker.mjs`, `tests/test_v2_9_permission_background.py`).** Enabled anti-throttling Chrome flags and dialog-scoped visibility checks for background tabs while rejecting ancestor `display: none` / `hidden` / `aria-hidden` containers, expanding non-MCP browser permission blocks (`notifications`, `bluetooth`, `usb`, `midi`, `pop-ups`, `local network`, `screen share`), and adding a per-button 3s cooldown in the headless worker.
- **Multi-round security & reliability hardening (`server.py`, `task_bus.py`, `activity_monitor.py`, `headless_resume.py`, `start.sh`, `start.ps1`).** Hardened SSRF/DNS checks, proxy headers, command guards, session scoping, dashboard XSS/fetch guards, LSP bounds, constant-time `hmac.compare_digest` on delegate control tokens, CRLF log-injection sanitization, `0o600` log creation mode, and Gemini lr26 nested sidebar cleanup.

## [v2.9.0] - 2026-12-26

### Added
- **Optional Tailscale Funnel free permanent domain mode (`start.sh`, `start.ps1`, `activity_monitor.py`, `.env.example`, `README.md`, `README.zh-CN.md`, `tests/test_v2_2_5_reliability.py`).** Set `MCP_TUNNEL_PROVIDER=tailscale` in `.env` to expose the local MCP server via foreground `tailscale funnel --https=443 http://127.0.0.1:<port>` on a free permanent `https://<machine>.<tailnet>.ts.net/mcp/<secret>` URL without buying a domain or re-adding Custom MCP entries on restart (keeping `cloudflare` Quick Tunnel as default and preserving immediate teardown when the terminal window closes). Hardened `activity_monitor.is_local_only_request` with explicit `Tailscale-User-*` forbidden headers alongside `Host` and `X-Forwarded-*` checks.
- **Minimal-privilege local runtime sync endpoint (`POST /activity/sync-runtime`, `mcp_server/runtime_sync.py`, `server.py`, `.env.example`, `tests/test_runtime_sync.py`).** Opt-in via `LOCAL_MCP_SYNC_SOURCE_DIR` (disabled when unset) and restricted to same-origin `127.0.0.1` admin POSTs; syncs only hardcoded allowlisted runtime code/static files (structurally excluding `.env`, `.mcp_secret`, `AGENTS.md`, and launcher scripts), rejects symlinks and path traversal, runs Python/Node syntax preflight before atomic `os.replace`, refuses writes while jobs or delegate I/O are active, and optionally triggers an in-place tunnel-preserving hot restart (`restart: true`).

### Fixed
- **Post-delegate sidebar toggle priority, CDP click retry & debug diagnostics (`scripts/headless-resume-worker.mjs`, `headless_resume.py`, `tests/test_v2_2_batch1.py`).** Prioritized `button[data-test-id="side-nav-menu-button"]` and localized main-menu buttons ahead of `side-nav-sparkle-button` in `inspectGeminiSidebarStateInPage`, added `cdpClickPoint` (`Input.dispatchMouseEvent`) + collapsed-rail retry clicks in `deleteGeminiChatInHeadless` so collapsed sidebars still expand after Angular hydration, nudged sidebar scroll before toggle-cycle fallback, and captured `gemini-sidebar-not-loaded-*.png` plus sanitized DOM diagnostics (`navTag`, `toggleAria`, `sampleTestIds`, screenshot basename) when `sidebar_not_loaded` persists.
- **Cross-dispatch Gemini Web stale composer draft bleed (`scripts/headless-resume-worker.mjs`, `tests/test_v2_2_batch1.py`).** Added `clearGeminiComposerDraft` (clearing Quill/contenteditable content and dispatching a bubbling `input` event so Gemini Web clears its persisted `/app` draft) on fresh `/app` entry prior to model-lock & `no_picker` hard-reload recovery and after screenshot capture on bounced-back `no_concrete_chat_url` / `prompt_not_inserted` exits — preventing a failed task's bounced prompt from auto-restoring into the next task's `/app` tab and making `isFreshHome` skip `no_picker` recovery.
- **Launcher single-instance guard & zombie-tunnel 502 fix (`start.sh`, `start.ps1`, `.gitignore`, `tests/test_v2_2_5_reliability.py`).** Added an atomic single-instance lock (`.start.lock.d` on macOS/Linux, exclusive `.start.lock` on Windows) plus pre-launch port/health checks so accidental duplicate launches exit cleanly without killing the existing `server.py` (preserving opt-in `--force` / `-Force` / `MCP_FORCE_RESTART=1` override), and invoked `cleanup` before pausing on exit in `start.sh` (and stopped child processes before `Read-Host` in `start.ps1`) so an exited server can never leave a zombie `cloudflared` tunnel returning HTTP 502.
- **Concurrent Gemini Web dispatch account spreading, per-account serialization & `Page.navigate` timeout rotation (`headless_resume.py`, `scripts/headless-resume-worker.mjs`, `tests/test_v2_2_batch1.py`).** Unnamed `dispatch_delegate_task` calls now dynamically prefer idle accounts (sorting by in-flight dispatch count, active delegate sessions, and AI Studio busy count), serialize same-account dispatches via per-account locks, yield `delete_delegate_chat` while a dispatch is in-flight, and catch initial `Page.navigate` timeouts (30s cap + 12s post-timeout poll cap) returning `navigate_timeout` / `dispatch_timeout` with `submission_state="not_sent"` for safe pre-send account rotation.
- **Post-delegate sidebar cleanup fallback & diagnostics (`scripts/headless-resume-worker.mjs`, `headless_resume.py`, `tests/test_v2_2_batch1.py`).** Added a `forceClickToggle` + reopen toggle-cycle fallback in `deleteGeminiChatInHeadless` (re-opening if the first toggle collapsed a genuinely expanded empty sidebar), added localized `主菜单`/`主選單` sidebar toggle selectors, and surfaced compact `sidebarDiag` (`exp/w/tog/conv`) in `sidebar_not_loaded` activity logs.
- **Gemini Web dispatch non-concrete `chatUrl` live-tab preservation & failure classification (`scripts/headless-resume-worker.mjs`, `headless_resume.py`, `tests/test_v2_2_batch1.py`).** Extended `urlDeadline` once (up to `+30s`) while Gemini Web is actively generating without a concrete `/app/<chat_id>` URL, stopped killing actively generating isolated tabs when URL assignment lags (preserving `delegateTabs` by `taskId` with a debug screenshot), fast-exited when the prompt bounces back into the composer, and returned `ok: false, reason: "no_concrete_chat_url"` (with `submission_state="not_sent"` for safe rotation vs. `"ambiguous"` when stopped without URL) instead of falsely succeeding after closing the tab.
- **AI Studio short-budget timeout starvation & red-team default timeout (`headless_resume.py`, `orchestrator/redteam.py`, `.env.example`, `tests/test_v2_2_4_aistudio_rotation.py`, `tests/test_v2_3_orchestrator.py`).** Raised `_DEFAULT_REDTEAM_TIMEOUT` (and `.env.example`) from `55s` to `85s`, checked `has_usable_next` (skipping quota-cooled or busy accounts) before slicing 25% off per-attempt timeout, and raised the `fail_fast_if_busy` slice floor to `95s` so short-budget reviews are no longer starved down to `41s`.

### Changed
- **License updated to `MITNC-1.1` (`LICENSE`, `README.md`, `README.zh-CN.md`).** Updated from `MITNC-1.0` to the MIT + No Capture License (`LicenseRef-MITNC-1.1`).

## [v2.8.4] - 2026-12-25

### Fixed
- **AI Studio Material-icon `aria-hidden` & nested `<ms-chat-turn>` rejection detection (`scripts/headless-resume-worker.mjs`, `tests/test_v2_4_parallel_explore.py`).** Added `allowSelfAriaHidden` to `actuallyVisible` exclusively for Material icon nodes in `hasTurnErrorDom` (preserving strict bounding-box, computed-style, and ancestor-visibility checks), expanded icon/error selectors (`.google-symbols`, `.material-symbols-rounded`, `.material-symbols-sharp`, `.model-error`), and fixed nested `<ms-chat-turn><div data-turn-role="Model|User">` resolution (`latestRole` fallback + `latestChatTurn.contains(latestTurnEl)`). Localized inline permission-denied cards are now accurately classified as `turnPermHit` / `submission_state="rejected"` (enabling retry/rotation) while nested user turns block stale errors and real model output/thought stays `unknown`.
- **Gemini Web dispatch hard-reload epoch guard, `no_composer` recovery & unified composer selectors (`scripts/headless-resume-worker.mjs`, `tests/test_v2_4_parallel_explore.py`).** Extracted `reloadGeminiHomeAndWait` (document-epoch token stamping, `Page.bringToFront`, cache-bypassing `Page.reload` / `Page.navigate`, post-reload `reloadAt`/`unloadGraceDeadline` timing, immediate login-redirect return, and strict `requireNewDoc` verification on `no_picker` recovery so stale pre-reload DOM is never accepted), extracted `captureGeminiDebugScreenshot` (adding `gemini-no-composer-*.png` diagnostics), removed incorrect `needs_human=true` on non-login `no_composer` timeouts, and unified shared `GEMINI_HOME_URL_RE` (end-anchored) and `FIND_GEMINI_COMPOSER_EXPR` (with `getComputedStyle` visibility + `[role="textbox"][contenteditable="true"]` fallbacks) across all 5 dispatch/resume composer paths.

## [v2.8.3] - 2026-12-25

### Fixed
- **AI Studio pure UI permission/quota rejection classification & service-unavailable routing (`scripts/headless-resume-worker.mjs`, `tests/test_v2_4_parallel_explore.py`).** Stripped turn timestamps and Material icon chrome from model-turn text extraction, scoped `hasTurnErrorDom` to exclude action buttons/footers/thought panels, added bounded ReDoS-safe metadata stripping (`TURN_META_ONLY_RE` / `stripTrailingTurnUiMeta` with `>=300`-char fast exit), expanded localized Chinese/English permission & quota card recognition, and merged fresh banner signals via `readSignal` so pure zero-output rejections return `submission_state="rejected"` (restoring browser-restart retry, account rotation, and Gemini Web fallback) while strictly preserving `unknown` whenever real output or thought appeared. Added `settleAistudioGeneratingBeforeError` (preserving `initialCur` activity/output and clamping sleep/eval timeouts to `totalDeadline`) to eliminate generating-state race conditions, updated `classifyGenerationError` to recognize `service is unavailable` and `Model isn't available right now` without being hijacked by `permHit`, and expanded Node regression tests to 28 behavior cases.

## [v2.8.2] - 2026-12-25

### Fixed
- **Gemini Web dispatch reliability & multi-account rotation timeout (`scripts/headless-resume-worker.mjs`, `scripts/delegate-to-gemini.py`, `tests/test_v2_4_parallel_explore.py`, `tests/test_v2_2_batch2.py`).** Scoped `inspectHomeExpr` `uploading` detection to visible indicators outside sidebar/message containers (preferring composer/upload scopes) and excluded sidebar spinners (`bard-sidenav`, `side-navigation-v2`, `mat-sidenav`, `nav`, `aside`) from `waitForGeminiSettled` with `button.input-area-switch` recognition — fixing hidden sidebar spinners that previously kept `uploading=true`, skipped `no_picker` reload recovery, and added 25s dead wait to attachment uploads. Added dynamic `totalDeadline` reserve for `loadDeadline` (preventing false `no_composer` on low remaining budget), unified the 8s reload reserve, and raised `delegate-to-gemini.py` task-creation dispatch POST timeout from hardcoded `100s` to bounded `15s–260s` so multi-account fallback rotation does not trigger premature `connection_failed`.
- **Headless sidebar rendering, delegate stall anti-oscillation & orphan watch retirement (`scripts/headless-resume-worker.mjs`, `headless_resume.py`, `tests/test_v2_2_batch1.py`).** Removed the hardcoded default `384 MB` V8 heap cap (`MAX_OLD_SPACE_MB` defaults to `0`, honoring explicit `MCP_WATCHER_MAX_OLD_SPACE_MB` with a `512 MB` floor) so Gemini Web's lazy sidebar history bundle no longer stalls in headless Chrome. Updated auto-delete chat cleanup to support `side-navigation-v2` containers/scrollers, call `Page.bringToFront()`, extend sidebar wait/timeout budgets (`54s` worker / `60s` Python), distinguish `sidebar_not_loaded` from `not_found`, and retry once with backoff. Hardened delegate stall detection with a bounded seen-signature cache (cap 32), monotonic turn/char high-water marks, and unified state clearing across turn transitions (`resumed`, `delegate_nudged`, `pending_cleared`, `approved_permission`, `idle`), and added a 45-minute max age (`_DELEGATE_WATCH_MAX_AGE_SECONDS`) to auto-retire orphaned ephemeral delegate watches and close their isolated tabs.

## [v2.8.1] - 2026-12-25

### Added
- **Configurable Gemini Web account priority (`headless_resume.py`, `.env.example`, `tests/test_v2_2_batch1.py`, `tests/test_v2_2_batch2.py`).** Added optional `MCP_GEMINI_WEB_ACCOUNTS` (comma-separated account priority order for unnamed Gemini Web delegation) while continuing to honor `MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS`. AI Studio account selection (`_order_by_idle`, `_reserve_next_account`, and `fail_fast_if_busy`) now also prefers accounts without active Gemini Web delegate sessions.
- **Actionable delegation failure diagnostics & repo-tree pruning (`scripts/delegate-to-gemini.py`, `examples/CLAUDE_DELEGATE_RULE.md`, `tests/test_v2_2_3_auto_context_sim.py`).** Added structured `diagnosis` and `recommended_actions` fields (rendered in both JSON and text output) plus `context_stats` propagation on Turn-1 retries and session replays so calling agents can self-recover without guessing. `_select_repo_tree_paths` now filters vendor/lock noise, caps untouched subdirectories, and normalizes changed paths relative to subdirectory `--cwd`.

### Fixed
- **Isolated live tabs for Gemini Web delegation (`scripts/headless-resume-worker.mjs`, `headless_resume.py`, `server.py`, `tests/test_v2_4_parallel_explore.py`).** Delegated Gemini Web tasks now run in isolated per-task live tabs (`delegateTabs`) instead of navigating back to `about:blank` after dispatch, preserving the live stream so mid-turn and final `report_task_done` MCP permission dialogs render and get auto-approved immediately. Includes pre-send unsent-draft cleanup (preventing `draft_present` deadlocks while strictly preserving `submit_unconfirmed` guardrails), decoupled in-flight vs. hold tracking, `convId`-normalized URL matching, AI Studio follow-up focus restoration, automatic leak-free tab teardown on completion/cancellation (`retire_delegate_task` / `close_delegate_tab`), and runtime Node regression tests.
- **Hardened AI Studio UI error & quota classification (`scripts/headless-resume-worker.mjs`, `tests/test_v2_4_parallel_explore.py`).** Tightened `PURE_AISTUDIO_UI_ERROR_NOTICE_RE` and `hasRealModelTurnOutput` (with length and whitelist bounds) to accurately distinguish pure UI permission/quota rejections from real model output without ReDoS or `submission_state` bypass, backed by 18 Node behavior cases.
- **Default read-only exploration across all delegation modes (`scripts/delegate-to-gemini.py`, `README.md`, `README.zh-CN.md`, `examples/CLAUDE_DELEGATE_RULE.md`).** All delegation modes now allow on-demand read-only repository lookup and follow-ups by default.

## [v2.8.0] - 2026-12-23

### Added
- **Session-level duplicate-read deduplication (`mcp_server/read_cache.py`, `server.py`, `.env.example`, `tests/test_v2_8_efficiency.py`).** Tracks file `mtime_ns`, size, SHA-256 prefix, and merged read line ranges per session (default threshold `>= 2 KB`, configurable via `MCP_READ_DEDUP` / `MCP_READ_DEDUP_MIN_BYTES`). Repeated unchanged `read_file` calls covering already-read ranges return a compact unchanged notice instead of re-injecting hundreds of duplicate lines into web context, with `force=True` override and automatic cache invalidation on writes, edits, rollbacks, and New Window handoff.
- **Userscript auto-inheritance of local default lock model (`headless_resume.py`, `server.py`, `scripts/gemini-mcp-auto-resume.user.js` v1.7.16).** `/activity/watcher/register`, `/activity/watcher/defaults` (new), and `/activity/watcher/handoff_prepare` now return `default_lock_model` from the host's `MCP_HEADLESS_LOCK_MODEL` env var so fresh `/app` pages and uncustomized tabs automatically adopt (or clear when unset) the user's local preference without poisoning server sessions or hardcoding model names, while supporting explicit `inherit` reset on off->on re-enable and respecting `Shift+Click` manual overrides across tabs.

### Changed
- **Tool schema slimming & consolidation (`server.py`, `activity_monitor.py`, `README.md`, `README.zh-CN.md`, `tests/test_v2_consolidation.py`).** Merged paired tools into unified `background_job` (`wait`/`list`/`stop`/`input`), `project_memory` (`list`/`read`/`save`), and `handoff` (`load`/`list`/`recent`/`save`/`clear`), made `swarm` and `worktree_manage` opt-in (`MCP_ENABLE_SWARM=1` / `MCP_ENABLE_WORKTREE=1` / `MCP_ENABLE_SWARM_TOOLS=1`), and tightened tool schemas/instructions — reducing default exposed tools from 25 to 20 and cutting per-turn fixed schema overhead while keeping legacy Python async helpers backward-compatible.
- **Higher batch throughput caps (`server.py`, `tests/test_v2_8_efficiency.py`).** Raised `read_file` batch limit from 6 files / 64 KB default to 10 files / 96 KB default (up to 256 KB), and raised `edit_file` atomic batch limit from 8 to 16 edits.

## [v2.7.0] - 2026-12-23

### Added
- **Fast read-only compiler diagnostics tool `check_diagnostics` (`mcp_server/diagnostics.py`, `server.py`, `tests/test_v2_7_diagnostics_context.py`).** Runs sub-second syntax and compiler diagnostics without triggering a full build: Swift (`swiftc -parse` preflight + idle-reaped `sourcekit-lsp` `publishDiagnostics` pool when `buildServer.json` or `Package.swift` is present, with smooth fallback), Python (`ast` + `compile`), JSON, JavaScript (`node --check`), and TypeScript (`tsc --noEmit`). Supports up to 12 paths or automatic Git dirty-file discovery when given a directory.
- **One-shot focused context packer `build_context_pack` (`mcp_server/context_pack.py`, `server.py`, `tests/test_v2_7_diagnostics_context.py`).** Combines local `codegraph_explore`, upstream `codegraph callers`, and AST/outline symbol-body extraction into a deduplicated, byte-budgeted context bundle in a single tool call, and automatically registers packed line ranges for Read-Before-Edit.
- **Isolated read-only Python Code Mode sandbox `run_readonly_script` (`mcp_server/code_mode.py`, `requirements.txt`, `server.py`, `tests/test_v2_7_code_mode_handoff.py`).** Powered by Rust `pydantic-monty` with zero direct filesystem/network/env access, exposing only whitelisted read-only host helpers (`list_files`, `read_text`, `search_text`, `file_outline`, `codegraph`) under strict timeout, memory, recursion, call-count, secret-redaction, and root-scope guardrails.
- **Long-session anti-compaction tracker and one-click New Window handoff (`mcp_server/session_budget.py`, `server.py`, `scripts/gemini-mcp-auto-resume.user.js` v1.7.15, `.env.example`, `tests/test_v2_7_code_mode_handoff.py`).** Tracks cumulative MCP tool output per session (configurable via `MCP_HANDOFF_WARN_BYTES`, default 180 KB), auto-saves a compact handoff snapshot before web compaction hits, highlights the userscript's new `换新窗·防压缩` button via `/activity/watcher/register`, and opens a clean `/app` tab with an auto-prefilled wakeup prompt via `/activity/watcher/handoff_prepare`.

## [v2.6.1] - 2026-12-23

### Added
- **Task-mode vs Chat-mode model lock awareness (`scripts/gemini-mcp-auto-resume.user.js` v1.7.14, `scripts/headless-resume-worker.mjs`, `tests/test_v2_2_2_model_lock.py`).** Detects Gemini Web's Chat/Task segmented mode buttons so Task mode automatically locks the base model (preventing false send blocks when the thinking-level submenu is hidden) while Chat mode keeps strict thinking-level locking.
- **Zero-quota Environment Doctor check, short-rate auto-retry, and cleaner command digests (`headless_resume.py`, `mcp_server/doctor.py`, `server.py`, `tests/test_v2_2_2_model_lock.py`).** Added a zero-quota `delegate_accounts` check to `/activity` Environment Doctor, single bounded wait + auto-retry for short AI Studio rate-limit notices (never misclassifying daily quota notices), and improved `_summarize_command` folding for nested heredocs and multiline calls.

### Changed
- **Dynamic model matching and open-source configuration cleanup (`.env.example`, `headless_resume.py`, `local_subagent.py`, `skills_scanner.py`, `scripts/delegate-to-gemini.py`, `scripts/gemini-mcp-auto-resume.user.js`, `scripts/headless-resume-worker.mjs`, `tests/`).** Replaced hardcoded model names with generic `Pro` / `Pro 高` defaults and dynamic target-model matching across picker fallbacks, post-response downgrade verification, per-model quota reset keys, and `MCP_HEADLESS_LOCK_MODEL` resolution (properly honoring explicit `off` and prioritizing `MCP_HEADLESS_LOCK_MODEL` over `--model`), and removed private rule/hook names from default scanners and test fixtures.

## [v2.6.0] - 2026-12-23

### Added
- **Read-only local code graph exploration tool `codegraph_explore` (`code_graph.py`, `server.py`, `tests/test_code_graph.py`, `tests/run-offline-tests.py`, `tests/test_v2_consolidation.py`).** Bridges the local `@colbymchenry/codegraph` CLI via absolute executable path (`shell=False`, zero new Python dependencies, optional `LOCAL_MCP_CODEGRAPH_BIN` override) to return symbol definitions, source snippets, upstream/downstream call chains, and blast radius in a single MCP call. Supports controlled lazy `.codegraph` indexing on safe Git repositories (explicitly rejecting `/` and `$HOME`), `--` option termination for flag-like queries, secret redaction, 48 KiB output capping, and clear fallback hints on missing CLI or timeout.
- **Code-graph-first sibling radar (`code_graph.py`, `orchestrator/sibling_radar.py`, `tests/test_code_graph.py`).** Upgraded `sibling_radar` to query existing local `.codegraph` callers first (shared 4.0s multi-symbol budget, never auto-indexing on the hot path), cleanly distinguishing genuine zero-caller results (`[]`, skipping redundant `git grep`) from unindexed, failed, timed-out, or malformed-JSON queries (`None`, smoothly falling back to `git grep`).

### Fixed
- **Delegated Gemini Web watcher startup delay and transient-unready backoff (`headless_resume.py`, `scripts/headless-resume-worker.mjs`, `tests/test_v2_2_5_reliability.py`).** Increased initial poll delay for newly dispatched delegated sessions from 6s to 15s to avoid premature redirects before freshly created chat URLs index, added up to 2 read-only same-account/same-URL re-navigations (at 8s and 18s within the 30s wait cap), and switched delegated `wrong_account_or_missing` / `load_timeout` / `no_composer` retries to a short 20s / 45s / 90s escalating backoff that resets on any successful observation (while preserving the 180s backoff for ordinary sessions).

## [v2.5.1] - 2026-12-20

### Added
- **Optional auto-delete for finished delegated Gemini Web chats (`headless_resume.py`, `scripts/headless-resume-worker.mjs`, `server.py`, `.env.example`, `tests/test_v2_2_batch1.py`).** Added opt-in `MCP_DELEGATE_AUTO_DELETE_CHAT` (`0` = keep history by default, `1` = auto-delete after completed `passed`/`failed` `report_task_done`, `passed` = delete only on `passed`). Cleanup runs asynchronously in the background without blocking report delivery and enforces multi-layer anti-accidental-delete guards: strict `/app/<chat_id>` whitelist tracked only from `dispatch_delegate_task`, same-origin non-`<main>` exact path matching, Shadow DOM–aware ambiguous-row rejection, pinned-chat hard blocking (`unpin-button`, row pin icons/attributes, and icon-stripped unpin labels), confirmation-dialog text validation, stale AI Studio session expiry before busy checks, and graceful shutdown interruption (`_POLLER_STOP.wait`).

## [v2.5.0] - 2026-12-20

### Breaking Changes
- **Free web-only AI channels (`server.py`, `local_subagent.py`, `scripts/delegate-to-gemini.py`).** Removed all Developer REST API backends and API-key fallback paths so delegated reviews, `ask_local_ai`, and red-team checks strictly run through free web channels (`aistudio_web` / `gemini-web`) or an explicit user-configured `LOCAL_MCP_EXTERNAL_AI_CMD`.
- **License updated to `MITNC-1.0` (`LICENSE`, `README.md`, `README.zh-CN.md`).** Adopted the MIT + NO CLAUDE License (`LicenseRef-MITNC-1.0`).

### Added
- **Native-agent-style async delegation handles and 256 KiB private report storage (`delegate_records.py`, `scripts/delegate-to-gemini.py`, `server.py`).** Added `--start`, `--poll <run_id|latest>`, `--poll-many`, and `--report <report_id>` with atomic `0600` private storage, explicit incomplete-report metadata (`report_complete`, `report_omitted_counts`), format-only recovery in the same verified chat, control-plane token binding (`control_request_token`), bounded read-only reconnection, and fail-closed anti-duplicate submission guarantees (`submission_state`).
- **Generic external command guard hook and command-position power guard (`safety.py`, `server.py`).** Added `LOCAL_MCP_COMMAND_GUARD` external pre-execution hook support and replaced blanket text matching with shell-aware command-position detection for host shutdown/reboot/halt/poweroff (allowing `xcrun simctl shutdown` while blocking wrapper/subshell/process-substitution/merged-flag bypasses).
- **Foreground short lease and synchronized manual pause (`headless_resume.py`, `server.py`, `scripts/gemini-mcp-auto-resume.user.js` v1.7.13).** Ordinary conversations now acquire short foreground leases to prevent foreground/headless races, pause automatically when a user draft is present, guard slow page loads and pre-send model drift, and sync the userscript's manual pause toggle (`auto_resume_enabled` -> `auto_resume_paused`) to the headless watcher daemon so paused tabs are never resumed in the background.

### Fixed
- **Delegation reliability and model defaults (`headless_resume.py`, `orchestrator/redteam.py`, `scripts/headless-resume-worker.mjs`, `scripts/delegate-to-gemini.py`, `task_bus.py`).** Honored `AI_STUDIO_MODEL` / `GEMINI_MODEL` environment defaults, hardened pre-send account rotation and `no_picker` recovery, added `fail_fast_if_busy` for red-team checks, preserved explore tools across format retries, allowed design token files, and improved JSON inner-quote repair.
- **Offline sandboxed test runner and full regression coverage (`tests/run-offline-tests.py`, `tests/`).** Added isolated credential-free offline test execution and aligned the full test suite to the new security and anti-duplicate contracts.

## [v2.4.15] - 2026-12-18

- AI Studio Web review and visual acceptance now continue while repo lookups yield new evidence, without a fixed default total. Two consecutive no-progress rounds stop exploration; time and a separately configured local manual limit still apply. The legacy caller flag `--explore-rounds` is accepted but ignored, including 0; a metadata-only round audit records requested/effective limits and terminal reasons. An incomplete review lists `unchecked` items instead of passing, including model-reported omissions or unresolved lookup deliveries. A format-only retry may run once before any evidence collection, within the original deadline; malformed reports after lookup remain incomplete rather than restarting from the original prompt. Invalid non-finite/non-positive timeouts are rejected. Gemini Web auto-resume and stall-nudge protections are unchanged.
- An attachment rejected by the provider no longer counts as new review evidence. Follow-up timeouts retain unchecked items, HTTP waits honor the remaining review budget, and session replay preserves the full collected text rather than clipping older rounds. If the full replay exceeds the existing 512 KiB request limit, the report makes the incomplete review explicit. The existing permission, manual-limit, and Gemini Web protections are unchanged.


- Gemini Web task claim/report notifications use the registered task's project Gate rather than the previous project's Gate. Private in-memory directory and project identities are checked at reply time; stale, absent, replaced or ambiguous contexts simply omit the optional heartbeat while preserving the successful task reply and session notices. Public task JSON and the Gate's security rules are unchanged.
- Monitor history retains its original project group after a restart; new project events use opaque canonical-root identities, keeping same-named projects separate without publishing local paths. Legacy records without a canonical identity retain their historical group. AI Studio rotation and follow-up events remain associated with the initial review group. Batch reads, command batches and multi-job waits spanning projects are explicitly classified as cross-project; workspace-root and unassigned events get descriptive groups. Running job summaries follow the selected project. Queried nonzero background exits are marked as errors, and queried completed/stalled/failed poll records remain visible. A new stall after observed output recovery generates a new warning event. The activity view folds only repetitive running polls for the same group and job set, with an option to show original rows; persisted audit history is unchanged.
- Fixed regression fixtures for isolated temporary workspaces and independent project scopes without weakening the service-directory, write-conflict or cross-project protections.

## [v2.4.14] - 2026-12-15

### Improved
- **Strict fail-closed model lock enforcement (`scripts/gemini-mcp-auto-resume.user.js` v1.7.3, `scripts/headless-resume-worker.mjs`).** Model locking now hard-blocks sending across all send paths (manual Enter / Send click even when auto-mention is off or the mention chip is already attached, foreground auto-resume, headless background auto-resume, and headless delegate dispatch) whenever the target model cannot be restored (e.g. after Gemini Web auto-downgrades due to high usage), displaying a red pill warning and floating toast instead of silently sending on a downgraded model. Shift+Click on the model-lock pill now also hints the active page model name for quick target configuration.

## [v2.4.13] - 2026-12-15

### Fixed
- **Half-screen / narrow-viewport top-left model picker locking (`scripts/gemini-mcp-auto-resume.user.js` v1.7.2, `scripts/headless-resume-worker.mjs`).** Unwraps the `<gem-button>` host in narrow layouts to click and read the inner `<button>` (preserving `aria-label`), supports `<gem-menu>` / `<gem-menu-item>` items whose short model label sits in `.sublabel` while still ignoring long descriptive subtitles and `upsell` entries, and dismisses `<gem-menu>` reliably via `.cdk-overlay-backdrop` (since synthetic `Escape` does not close `<gem-menu>`) so an unmatched lock target never leaves the top-left menu open or causes accidental model switches.

## [v2.4.12] - 2026-12-14

### Fixed
- **Per-project `work_gate` and background-job isolation across concurrent windows (`orchestrator/guard.py`, `mcp_server/work_gate_tool.py`, `server.py`).** Multiple browser tabs or sessions working on different projects no longer share a single mutable gate state, modified-file counter, test/review status, or background-job heartbeat. Gate scopes are now resolved per project root across file tools, `run_command`, `work_gate`, `session_handoff` / `read_handoff`, and background-job tools (`wait_background_job`, `get_background_job`, `send_job_input`).
- **Hardened shell command analysis for `git commit` gating and test detection (`orchestrator/guard.py`).** Accurately parses nested subshells, command substitutions, here-docs, `cd` / `git -C` / `env` / `sudo` / `xargs` / `find -exec` wrappers, POSIX function definitions, and shell `-c` payloads with trailing or inline options across `sh`, `bash`, `dash`, `zsh`, and `ksh` (including `zsh`/`ksh` inline `-o<optname>` and `-co<optname>` forms).
- **Tampermonkey auto-resume model preservation (`scripts/gemini-mcp-auto-resume.user.js` v1.7.1).** Prevents the auto-resume userscript from accidentally switching the active web model mid-session.

## [v2.4.11] - 2026-12-13

### Added
- **Hybrid detached background worker and `0600` persistent run ledger in `scripts/delegate-to-gemini.py`.** CLI runs now detach the actual execution into an independent session (`start_new_session=True`) while the foreground command silently waits with zero extra model tokens, so interrupting or disconnecting the foreground client (`Ctrl+C`, `SIGTERM`, or terminal timeout) no longer kills an in-flight review or delegation.
- **Run inspection and recovery flags:** `--status <run_id|latest>` prints live state/PID/elapsed time (and final output once complete), `--resume <run_id|latest>` re-attaches to a running or finished run, `--list-runs` lists recent runs, `--runs-dir <path>` overrides the ledger directory (default `~/.gemini-local-mcp/delegate-runs`, mode `0700`), and `--no-detach` (or `DELEGATE_NO_DETACH=1`) runs in-process.
- **Lifecycle hardening and regression tests:** atomic `0600` ledger writes, immediate `.req.json` cleanup after read or on worker failure, bounded child reaping on normal exit and crash detection (`worker_died`), startup-grace and missing-ledger exit guards on `--resume`, `SystemExit` capture in the detached worker, option-aware control-flag stripping, `realpath` directory matching for `latest`, and live-run protection during automatic pruning (keeps newest 40 runs).

## [v2.4.10] - 2026-12-13

### Fixed
- **Headless Chrome is closed gracefully.** Closing a pooled browser (idle reaper, account close, permission-denied restart, worker shutdown) and the short-lived browser that reads an external profile's cookies now send `Browser.close` and wait for Chrome to exit on its own (one shared deadline for sending the command and waiting: 5 s, 2 s on worker shutdown) before killing the process group. Before, the group was SIGTERMed right after `Browser.close`, or with no `Browser.close` at all when reading cookies failed, so the profile was recorded as crashed (Chrome then offers to restore pages) and freshly rotated sign-in cookies could be lost.
- **No more cookie cloning from external profiles by default** (`MCP_SYNC_EXTERNAL_COOKIES`, default `0`). Copying a Google session into a second browser leaves two jars sharing one session: the busy jar keeps rotating `__Secure-1PSIDTS`, while the less active jar stays on the old value and can be signed out by Google after a day or two. Each tool should maintain its own signed-in profile; set `MCP_SYNC_EXTERNAL_COOKIES=1` only if you explicitly want to copy cookies from `LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR`.

## [v2.4.9] - 2026-12-13

### Changed
- **Google Search grounding is now ON by default** (`MCP_AISTUDIO_GROUNDING` defaults to `1`): reviewers can look up current docs and API changes, which makes findings more reliable. Free accounts can use it; v2.4.8 showed the v2.4.7 "grounding causes permission denied" claim was wrong. Set `MCP_AISTUDIO_GROUNDING=0` to turn it off; only then does a switch that stays on block sending with `tools_not_set`.

## [v2.4.8] - 2026-12-13

### Fixed
- **Corrects the v2.4.7 root cause.** The v2.4.7 note blamed Google Search grounding on the free tier; that was wrong (free accounts can use grounding, and earlier runs had it on without failing). The evidence captured with the failure shows the page banner `Failed to generate content: permission denied. Please try again.` together with **HTTP 401 on `MakerSuiteService/GenerateAccessToken`**: the long-running pooled headless Chrome for that account could no longer mint an access token. The v2.4.7 server restart relaunched the browsers, which is why the failures stopped.
- On `permission_denied` the worker now closes that account's pooled headless Chrome and retries once on the **same** account, only when at least 2 minutes of the run budget remain and the account has no kept follow-up session (otherwise it rotates at once); if the retry merely times out, the original `permission_denied` is reported; the relaunch passes through accounts.google.com and renews the session without re-injecting cookies. Only if the retry fails does the server rotate to the next account. A successful retry carries `retried_after: "permission_denied"`.
- A generic `Failed to generate content` banner is no longer reported as permission denied: it is `permission_denied` only when the text says so or this turn's network log has a 401/403; otherwise the new `generation_failed` reason carries the page text verbatim. `generation_failed` rotates accounts and counts as unusable for the Gemini Web fallback.
- When the AI Studio page keeps spinning and no composer appears within 25 s (seen together with the same 401), the worker reopens the page once and waits again before reporting `ui_not_ready`.
- Note for self-hosted setups: the CLI sends the literal default model id `gemini-2.5-pro`; if your AI Studio page lists a different model name, every account will fail with `model_not_set`. Set `AI_STUDIO_MODEL` in your `.env` to match a model name shown on your page.
- The tool-switch and model verification checks from v2.4.7 stay: they are still useful safeguards, just not the cause of the 401 errors.

## [v2.4.7] - 2026-12-12

### Fixed
- **Root cause of the whole-batch "permission denied" on AI Studio**: the worker never touched the Run settings tool switches, so "Grounding with Google Search" stayed on (AI Studio's default). When the model decided to search mid-generation, the free tier answered HTTP 403 after minutes of work. The worker now turns Google Search grounding off, Code execution on and URL context off before every send (override with `MCP_AISTUDIO_GROUNDING`, `MCP_AISTUDIO_CODE_EXECUTION`, `MCP_AISTUDIO_URL_CONTEXT`), re-reads the switches, expands a collapsed Tools section when needed, and refuses to send with `tools_not_set` if grounding is still on.
- **Wrong model**: broad generation-prefix matching could accept a different default model of the same generation. Only the specific target model name matches now, and the label is verified after selection; a mismatch stops with `model_not_set` and rotates to the next account.
- `model_not_set` and `tools_not_set` on every account fall back to the free Gemini Web tier.

### Added
- `logs/aistudio-runs.log`: one line per send with the model label and tool switch states (capped at 256 KB).

## [v2.4.6] - 2026-12-12

### Fixed
- When every AI Studio account answers "permission denied" (seen as a whole batch of HTTP 403 after minutes of generation), the CLI now falls back to the free Gemini Web tier instead of stopping. An account counts as unusable when its last attempt was out of quota, blocked by unacknowledged media terms, or refused with "permission denied"; busy, timeout and "no time left" still never trigger the fallback.

## [v2.4.5] - 2026-12-12

### Improved
- **Smarter long-poll background waiting (`server.py`)**:
  - **75s long-task guidance**: Running `wait_background_job` responses now guide models to pass `timeout_seconds=75` on follow-up polls for long builds/tests (cutting poll round-trips roughly in half) and remind them they can interleave independent read-only work.
  - **Incremental log delta output**: Subsequent running polls track `last_reported_offset` and return only newly appended log bytes (or a single compact no-new-output line when idle), preventing repeated tail logs from bloating model context while keeping `timeout_seconds=0` instant snapshots full-tail.
  - **Activity log collapse & process-tree liveness probe**: Consecutive incomplete polls no longer spam `activity.log` on every cycle (logging poll #1, every 5th poll, snapshots, and completion), and starting from poll #3 (as well as in stall warnings), responses include aggregated process-tree CPU usage (`ps -eo pid=,ppid=,%cpu=`) plus new-byte delta so models can immediately distinguish active compilation from a hung process.

## [v2.4.4] - 2026-12-12

### Fixed
- **Stateless HTTP session continuity (`server.py`)**: `_extract_session_info` previously fell back to `sess-{id(ctx.session) & 0xFFFF:04x}` whenever `mcp-session-id` was absent. In `stateless_http=True` mode (such as Gemini Web over Streamable HTTP), every tool call constructs a fresh `ctx.session` object, causing a brand-new ephemeral session ID per call and falsely failing `work_gate` mechanical checks (`file not read`, `search_files not called`, or `approve_plan` reverting to `PLAN`), as well as breaking action-rule deduplication and background job notifications. When `mcp-session-id` is absent, `_extract_session_info` now falls back to a stable key (`client:<client_name>` or `default`), while preserving explicit `mcp-session-id` isolation for stateful clients.
- Bumped `SERVER_VERSION` to `2.4.4` to align runtime version reporting with the changelog.

## [v2.4.3] - 2026-12-12

### Fixed
- A job with images no longer stops with "needs human" when the only AI Studio accounts left with quota have not acknowledged the media-upload terms: such accounts count as unusable today, like accounts out of quota, so the CLI falls back to the free Gemini Web tier. Each account is judged by its last attempt; busy, timeout and "no time left" never trigger the fallback.

## [v2.4.2] - 2026-12-12

### Added
- **Exploration budget that fits the change**: the reviewer is told 4 rounds (2 for visual acceptance), doubled for big changes (more than 8 files or 40 KiB of diff), and may continue up to 8 rounds when it still needs files; rounds only cost quota when it asks. An explicit `--explore-rounds` stays a hard limit. The report now has `explore_rounds` (`used` / `planned` / `max`) and `explore_limit_hit` (`rounds` or `time`) with a matching next action, so a review cut short is never mistaken for a complete one. When the run's time is nearly used, the reviewer is asked for its verdict instead of the run timing out.
- **New reviewer tools**: `view` attaches an image or PDF from the repo to the next turn; `screenshot` captures the app in the iOS Simulator on request (only when `--sim-bundle-id` and an explicit `--sim-device` are given); `diff` shows the full uncommitted diff of one file (or a new file's content) when the packed diff was truncated; `test_log` searches or pages through the full test output, not just the 12K tail; `grep` takes `ignore_case` and now also searches new untracked files. Kept chats accept attachments on follow-up turns.
- **`--test-output-file` + `--test-exit-code`**: hand over a test run you already did instead of running `--test-cmd` again.

### Fixed
- Files inside a new, untracked folder were invisible to the reviewer (`git status` listed only the folder); they are now packed individually.
- Changed files left out of the prompt (binary, over budget, very large, truncated) are now listed under "Changed Files Not Shown In Full" so the reviewer knows to fetch them.
- `--test-cmd` was killed after 5 minutes regardless of `--timeout`, failing normal iOS test suites; it now follows `--timeout` (up to 1 hour). The default `--timeout` is 1500 s for the whole run.
- Repo tools run git with `--no-ext-diff` / `--no-textconv` instead of a blank `GIT_EXTERNAL_DIFF`, which broke `git diff`.
- **AI Studio media-upload terms dialog**: the first image upload on an account shows a terms dialog that used to block the run until timeout (and its "Generating" illustration was mistaken for a running answer). It is now detected at once: the turn fails over to the next account, and a follow-up keeps its chat and continues without the image (`images_blocked` in the report). The dialog is never accepted for you unless you set `MCP_AISTUDIO_ACK_MEDIA_TERMS=1`.
- **Orphaned headless Chrome**: a worker killed hard could leave headless Chrome holding an account's profile, so the account was reported as "login in progress" for hours. The worker now clears such orphans at start-up and before each launch (headless, parent gone, exact profile only; visible login windows are never touched), tracks every Chrome it starts, refuses new launches while shutting down, and closes all of them in one pass on exit. The server gives the worker 10 s to exit cleanly.
- `run_not_started` and `ui_not_ready` failures now save a debug screenshot like timeouts do; only the newest 40 are kept.
- Accounts whose quota is used up no longer block the whole-rotation retry on transient browser failures.
- Design token files (`DesignTokens.swift`, `design-tokens.json`) are no longer refused as "sensitive" because their name contains "token".

## [v2.4.1] - 2026-12-12

### Added
- **Reviews judge against your own rules**: every delegated review now carries the project's `AGENTS.md` / `CLAUDE.md` (working directory and git root) plus any global rule files listed in `DELEGATE_RULE_FILES` (env or `.env`, `:`-separated). They go before the repository context so prompt truncation never drops them, are redacted and size-capped (64 KiB each, 160 KiB total; the file that crosses the total is shortened and later ones are listed as omitted), sensitive files are refused, a project rule file that links outside its repo is skipped, and the reviewer is told to cite the rule it applies and to ignore rules about how the assistant talks to the user. The report lists the files under `rules`. Gemini Web fallback gets the same files as a read-first list. `--no-rules` turns it off for one run.

## [v2.4.0] - 2026-12-12

### Added — Delegation that works like a native sub-agent
- **Parallel accounts**: the headless worker now keeps one queue per Google account instead of one global queue, and the Python side routes worker replies by request id through a reader thread (`_worker_rpc`). Three delegated reviews on three accounts now run at the same time instead of back to back. A slow job no longer kills the worker on timeout; only a dead or broken worker is restarted.
- **Idle accounts first**: rotation tries accounts that are not busy before busy ones, and waits up to 5 minutes for a free account when all are busy. `account_busy` is a rotatable failure.
- **Multi-turn repo exploration** (`--explore-rounds`, default 4 for review modes, 2 for visual acceptance): the reviewer can answer with `{"requests":[...]}` and the CLI runs read-only tools (`read`, `grep`, `ls`, `git_log`, `git_show`, `git_blame` in `scripts/delegate_explore.py`) inside the working directory, then sends the results back in the same AI Studio chat. Tools refuse paths outside the repo and sensitive files, cap output, and redact secrets. If the chat is lost, the task and everything already read are replayed once into a fresh chat. The report lists what was read under `explored`.
- **Kept chats**: `POST /activity/delegate/aistudio-web` accepts `keep_session`; new `POST /activity/delegate/aistudio-web/followup` and `/close` endpoints continue or close that chat. A kept chat holds its account until closed or idle for 10 minutes.
- **Multi-screen Simulator capture**: `--sim-shot 'NAME[@light|@dark]: launch args'` (repeatable) captures several screens in one run, switches light/dark per shot and restores the Simulator's appearance afterwards. Requires an explicit `--sim-device` UDID. `--sim-save-dir` keeps the PNGs.

### Changed
- One extra full rotation when every account failed for browser-level transient reasons (`ui_not_ready`, `composer_lost`, `timeout`, …) and at least 90 s remain. Quota failures are never retried.
- Opening aistudio.google.com timing out now counts as `ui_not_ready` and rotates to the next account.
- Report budget for the AI Studio paths raised from 3 KiB to 8 KiB so each finding can carry file:line evidence (the Gemini Web task-bus fallback keeps its 3 KiB cap).

## [v2.3.0] - 2026-12-12

### Added — Auto-Orchestrator Guardrail System & Modular Server Refactoring
- **Pre-Action Guardrails (`orchestrator/guard.py`, `orchestrator/redteam.py`, `mcp_server/work_gate_tool.py`)**:
  - **Read-Before-Edit**: Tracks files and line ranges read per session; blocks `edit_file` / `write_file` on unread existing files while letting small single-file edits on already-read files pass through a zero-friction fast track (`MCP_FAST_TRACK_MAX_LINES=15`).
  - **Automatic `PLAN -> EXECUTE` State Machine (`work_gate`)**: Non-trivial edits require submitting a structured plan (`goal`, `current_state`, `alternatives`, `sibling_scan`, `planned_files`, `verify_plan`). Mechanical checks verify all existing planned files were read and `search_files` was run, then optional free high-thinking AI Studio Web red-team review (`MCP_REDTEAM_ENABLED=1`, `MCP_REDTEAM_TIMEOUT=30s`, graceful degradation on quota/timeout) challenges the plan. Clean plans auto-unlock `EXECUTE` with zero manual click; only genuine blockers or oversized file counts (`MCP_ORCHESTRATOR_MAX_AUTO_FILES=8`) pause in `BLOCKED_NEED_USER`.
- **In-Flight Guardrails (`hooks_engine.py`, `orchestrator/sibling_radar.py`, `orchestrator/guard.py`)**:
  - **Pre-Write Hard Syntax Gate (`MCP_SYNTAX_GATE=1`)**: Validates `.py` (`compile`), `.json` (`json.loads`), `.js`/`.mjs` (`node --check`), and optional `MCP_AUTO_VERIFY_CMD` (`shell=False`) before touching disk; invalid writes are rejected cleanly without corrupting files.
  - **Sibling Callsite Radar & Pitfall Memory (`MCP_SIBLING_RADAR=1`)**: Appends up to 5 cross-file `git grep` callers and matching `.web-ai-memory` pitfall titles on `read_file(symbol=...)` and symbol-changing `edit_file` operations.
  - **Anti-Thrash Auto-Revert (`MCP_ANTI_THRASH_LIMIT=2`)**: Automatically reverts the session back to read-only `PLAN` mode after consecutive rework edits on the same file or consecutive test failures, blocking blind patching.
- **Closing Guardrails (`hooks_engine.py`, `orchestrator/guard.py`, `server.py`)**:
  - **Action-Scoped Rule Reminders**: Injects concise, deduplicated rules only when triggered by matching actions (e.g., visual verification after UI/Swift edits, explicit file staging on `git add`/`commit`).
  - **Anti-Forgetfulness Heartbeat**: Appends a compact single-line `[Gate: ...]` status bar only when uncommitted code edits exist (0 bytes when idle).
  - **Hard `git commit` Gate (`MCP_COMMIT_GATE=1`)**: Blocks `git commit` (including chained shell segments) until automated tests pass and `work_gate(action='mark_review', passed=True)` is recorded, with audited one-time emergency bypass (`action='bypass_commit'`).
- **Modular Codebase Organization (`orchestrator/`, `mcp_server/`)**:
  - Extracted reusable file/SHA-256 atomic utilities (`mcp_server/file_utils.py`), Environment Doctor (`mcp_server/doctor.py`, now including v2.3.0 Orchestrator status), and `work_gate` handler (`mcp_server/work_gate_tool.py`) out of `server.py` while keeping 100% backward compatibility.
  - Renamed the public MCP tool `swarm_board` to `swarm` (retaining a Python-level `swarm_board` alias for internal backward compatibility).

## [v2.2.5] - 2026-12-12

### Fixed — AI Studio Web reliability, thinking-level verification, Gemini Web dispatch
- **Headless Chrome rejected by AI Studio (`scripts/headless-resume-worker.mjs`)**: headless Chrome announced itself as `HeadlessChrome`, so `GenerateAccessToken` answered 401 `unauthorized_client` and runs failed with "permission denied". Every CDP session and the launch flags now present a regular Chrome user agent with matching client hints (`Network.setUserAgentOverride` + `userAgentMetadata`).
- **Wait like a person (`headless-resume-worker.mjs`)**: AI Studio and Gemini Web now wait at least 10 s after navigation and until the model picker shows a model name with no spinners before choosing a model, typing or sending. False "signed out" detection during the brief accounts.google.com redirect gets an 8 s grace period, and cookies are only re-injected on real `auth_required`.
- **Thinking level is verified, not best-effort**: AI Studio reads the thinking select back after choosing it and refuses to send (`thinking_not_set`) if it is not the requested level. Gemini Web opens the model menu, selects 思考等级 → 高 (High) in the submenu and re-opens the menu to confirm it is checked; otherwise it refuses to send (`thinking_not_high`).
- **Gemini Web `@` connector mention**: the menu only opens on a real key event, so `@` is now sent with `Input.dispatchKeyEvent` and only the first word of the app name is typed before picking the filtered `menuitem`. Stale drafts are cleared before retrying; if the menu still does not appear, the mention is sent as text and a screenshot is saved to `~/.gemini-local-mcp/debug/`.
- **Long prompts and long runs**: prompts over 8 000 characters are filled natively with a final `insertText` keystroke; the generation timeout ceiling went from 420 s to 1200 s; when the deadline hits with a finished answer on screen it is returned instead of a timeout; the first-save "Save to Google Drive" dialog is answered with "Temporary chat".
- **Evidence on failure**: permission, timeout and thinking failures attach a screenshot path and the failing network responses / page state to the error.

### Added
- `delegate-to-gemini.py --base <rev>` reviews `git diff <rev>` (e.g. a whole feature branch) and `--path <pathspec>` (repeatable) splits a large change into smaller reviews.
- JSON report parsing tolerates prose or thinking text before the report, trailing commas, unescaped backslashes (e.g. Swift key paths) and raw double quotes inside strings; on failure the raw answer is saved to `~/.gemini-local-mcp/debug/`, and one retry with a JSON-only reminder runs on the same free tier.
- `MCP_GEMINI_WEB_EXCLUDE_ACCOUNTS`: accounts never used for Gemini Web dispatch.
- `DELEGATE_GEMINI_FALLBACK`: Gemini Web fallback now happens only when every AI Studio account reports its free quota exhausted (set `any` for the old behaviour), so failed runs no longer leave half-finished chats in Gemini Web.

## [v2.2.4] - 2026-12-11

### Added & Fixed — Multi-Account AI Studio Web Rotation & Angular Input Reliability
- **Multi-Account AI Studio Web Rotation (`headless_resume.py`, `local_subagent.py`, `scripts/delegate-to-gemini.py`, `.env.example`)**:
  - Added automatic multi-account rotation for `run_aistudio_web_task` when `account_id` is empty or `"auto"`, resolving account order from `MCP_AISTUDIO_ACCOUNTS` -> `<LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR>/accounts.json` (`accountOrder` -> `activeAccount` -> remaining enabled accounts without `aistudio-web` in `disabledTiers`) -> `~/.gemini-local-mcp/watcher-profiles/*` -> default `acct-1`.
  - Added Pacific-day (`America/Los_Angeles`) daily quota ledger (`_AISTUDIO_QUOTA_EXHAUSTED`) + read-only `<LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR>/quota-state.json` checking, automatically failing over to the next healthy account on `quota_exceeded`, `auth_required`, `run_not_started`, `ui_not_ready`, or `timeout` within a unified wall-clock budget.
  - Propagated the actual rotated `account_id` into `delegate-to-gemini.py` and `ask_local_ai` (`local_subagent.py`) outputs.
- **AI Studio Web UI DOM Input & Run Detection Fix (`scripts/headless-resume-worker.mjs`)**:
  - Replaced raw JS textarea `.value` assignment with native CDP `Input.insertText` so Angular Material change detection enables the Run button reliably.
  - Expanded composer, Run button (`/^Run\b/i` / `/^运行/`), Stop/Running indicator, and `ms-chat-turn[data-turn-role="Model"]` selectors to eliminate false `run_not_started` failures.
- **Startup `.env` Auto-Load (`server.py`)**:
  - Auto-loads repo-local `.env` defaults (`if key not in os.environ`) before module imports so hot-restarts pick up newly added `.env` flags without overwriting live-switched workspace state.

## [v2.2.3] - 2026-12-11

### Added — `--auto-context` Cross-File Caller Packing & Zero-Token iOS Simulator Auto-Capture
- **Automatic Cross-File Caller & Repo Tree Packing (`scripts/delegate-to-gemini.py`, `server.py`)**:
  - Enabled `--auto-context` by default (opt-out via `--no-auto-context`, configurable via `--max-auto-context 0..20`, default `12`) and raised `--context-file` cap from `8` to `20`.
  - Extracts modified symbol definitions and non-generic file stems from `git diff`, runs local `git grep -l -F -- <symbol>` (`shell=False`) to find unmodified repository callers/references, ranks by symbol hit count and directory proximity, filters out sensitive/binary/symlink/lock/minified/vendor files, and packs top callers + a compact `git ls-files` tree (up to 200 paths) into AI Studio context.
  - Raised `/activity/delegate/aistudio-web` prompt UTF-8 ceiling from `256 KiB` to `512 KiB` and added safe UTF-8 boundary truncation (`480 KiB` cap) in `delegate-to-gemini.py`.
- **One-Command Zero-Token iOS Simulator Auto-Capture (`scripts/delegate-to-gemini.py`, `examples/CLAUDE_DELEGATE_RULE.md`)**:
  - Added `--sim-capture`, `--sim-bundle-id`, `--sim-launch-arg` (repeatable), `--sim-wait` (`0..30s`, default `2.5s`), `--sim-device` (default `booted`), and `--sim-save` (optional persistent `.png` path; temp files auto-cleaned in `finally`).
  - Launches the target iOS app with launch arguments via `xcrun simctl launch --terminate-running-process` (`shell=False`), captures a PNG via `xcrun simctl io <device> screenshot`, and injects it seamlessly into `--attach` for both `aistudio-web` and `gemini-web`.

## [v2.2.2] - 2026-12-11

### Added — Dual-Side Gemini Web Model Lock & Built-In `aistudio-web` Pro Quota Priority
- **Dual-Side Gemini Web Model Lock (`scripts/gemini-mcp-auto-resume.user.js` v1.7.0, `scripts/headless-resume-worker.mjs`, `headless_resume.py`, `server.py`, `.env.example`)**:
  - Added a dedicated **Model Lock** toggle pill (`锁模型：Pro`, click to toggle, `Shift+Click` to customize target model, cross-tab `localStorage` sync) with serialized in-flight locking, active-typing/overlay deferral, consecutive `option_not_found` backoff, upgrade-CTA skipping, and safe `Escape` cleanup.
  - Added `ensureLockedModelInHeadless(cdp, lockModel)` invoked before background auto-resume and CDP delegate task dispatch, persisting per-session `lock_model` (including explicit `"off"` overrides over `MCP_HEADLESS_LOCK_MODEL`) across restarts.
- **Built-In Google AI Studio Web UI (`aistudio-web`) Pro Daily Quota Backend (`scripts/headless-resume-worker.mjs`, `headless_resume.py`, `server.py`, `scripts/delegate-to-gemini.py`, `local_subagent.py`)**:
  - Added native headless Chrome CDP automation for `https://aistudio.google.com/prompts/new_chat` (`runAiStudioWebInHeadless` / `run_aistudio_web_task` / `POST /activity/delegate/aistudio-web`) using the user's logged-in Google AI Pro account daily **High thinking** quota with **zero API key required** and native CDP `--attach` upload.
  - Updated `delegate-to-gemini.py --backend auto` to prioritize **`aistudio-web` -> `gemini-web`** automatically (retaining `--backend ai-studio` for explicit Developer REST API usage).
  - Updated `ask_local_ai` (`local_subagent.py`) to automatically fall back to built-in headless `aistudio-web` when `LOCAL_MCP_EXTERNAL_AI_CMD` is not configured.

## [v2.2.1] - 2026-12-11

### Added — Google AI Studio Priority Routing & Auto-Fallback
- **AI Studio First + Gemini Web CDP Fallback (`scripts/delegate-to-gemini.py`, `.env.example`)**:
  - Added `--backend auto|ai-studio|gemini-web` (default `auto`), `--thinking low|medium|high|xhigh` (default `high`), `--model` (default `gemini-2.5-pro`, or `AI_STUDIO_MODEL` / `GEMINI_MODEL`), `--context-file` (up to 8 extra read-only files), and `--api-key` (or `GEMINI_API_KEY` / `GOOGLE_API_KEY` / `AI_STUDIO_API_KEY` / `AI_STUDIO_API_KEY_FILE` in env, `.env`, or `.env.secrets`).
  - In `auto` / `ai-studio` mode, the CLI executes `--test-cmd` locally, captures bounded `git diff` + full changed source files + `--context-file`s, encodes `--attach` images/PDFs as `inlineData`, enforces `thinkingConfig` (`thinkingLevel` for Gemini 3/4, `thinkingBudget` for Gemini 2.5), and outputs a secret-redacted `<= 3 KiB` JSON report (overriding `status` to `failed` if local `--test-cmd` fails).
  - Automatically falls back to Gemini Web CDP when no AI Studio key is configured, on HTTP `402`/`403`/`429`/`5xx`, network/timeout errors, or oversized inline payloads (`> 15 MiB`).
- **Updated Claude Code Delegation Rules (`examples/CLAUDE_DELEGATE_RULE.md`)**:
  - Documented AI Studio's no-MCP limitation and instructed Claude Code when to pass `--context-file` vs. `--backend gemini-web` for full-repo exploration.

## [v2.2.0] - 2026-12-11

### Added — Clean-Room Delegate Mode & Native CDP `--attach`
- **Local Delegate Task Bus (`task_bus.py`, `server.py`, `activity_monitor.py`)**:
  - Opt-in Delegate Mode (`MCP_ENABLE_DELEGATE=1` or `--enable-delegate`, default `0` preserving the 20-tool default matrix) exposing `get_pending_task` (read-only) and `report_task_done` (write) MCP tools plus localhost-only, same-origin, constant-time `X-MCP-Secret`-authenticated control-plane routes (`/activity/delegate/tasks`, `/activity/delegate/tasks/{task_id}?wait=0..60`, `/activity/delegate/tasks/{task_id}/cancel`).
  - Strict `<= 3 KiB` UTF-8 structured JSON report cap (`status`, `summary`, `tests_passed`, `blockers`, `mediums`, `minors`, `next_actions`, `artifacts`) with `secrets_guard.redact_secrets()` enforcement, `dispatching -> pending -> running -> passed|failed|needs_human|cancelled` race-free state machine, and non-evicting active task capacity guardrails.
  - Hardened attachment validation: up to 6 local image/PDF/text files (`<= 20 MiB` each), macOS case-insensitive APFS path normalization, workspace/system-temp boundary enforcement, and credential/secret filename & directory blocking.
- **Native Chrome CDP `--attach` & Auto-Dispatch (`scripts/headless-resume-worker.mjs`, `headless_resume.py`)**:
  - Uploads local screenshots/PDFs natively into Gemini Web's vision pipeline via `DOM.setFileInputFiles` (with `Page.setInterceptFileChooserDialog` and upload-progress polling), selects `@Web AI Local MCP`, verifies prompt insertion and submission (supporting multi-account `/u/<N>/app/<id>` URLs), and enforces unified worker deadlines + RPC `id` verification.
- **Zero-Token Blocking CLI & Claude Code Drop-In Rule (`scripts/delegate-to-gemini.py`, `examples/CLAUDE_DELEGATE_RULE.md`)**:
  - Stdlib-only CLI (`--mode verify|review|verify-and-review|visual-acceptance|custom`, `--cwd`, `--test-cmd`, `--attach`, `--no-cdp`, `--format json|text`) that bypasses proxy env vars for loopback, auto-reads `.mcp_secret`, blocks locally with **0 external LLM tokens spent waiting**, and returns exit codes `0` (`passed`), `1` (`failed`), `4` (`needs_human`), or `2` (error/timeout).
  - Includes a ready-to-paste `CLAUDE.md` rule template in `examples/CLAUDE_DELEGATE_RULE.md`.

## [v2.1.0] - 2026-12-10

### Added — Kernel Reliability, Concurrency & Security Enhancements (Batch 1)
- **Optimistic-Lock CAS (`expected_sha256`) & Raw-Byte Hash Headers (`server.py`)**:
  - `read_file` headers now include `sha256:<16hex>` computed from raw file bytes.
  - `edit_file` (both single and batch `edits`) supports optional `expected_sha256` optimistic-lock compare-and-swap validation to prevent silent clobbering on concurrent edits.
- **Runtime `.mcp_secret` Redaction & Hard Block on `[REDACTED` Write-Back (`secrets_guard.py`, `server.py`)**:
  - `secrets_guard.redact_secrets()` registers and masks the active runtime `/mcp/<secret>` literal alongside `.env.secrets` and `.mcp_secret` on disk.
  - `edit_file` and `write_file` hard-reject any edit that introduces new `[REDACTED` placeholder tokens, preventing redacted tool output from overwriting real credentials or configs.
- **Structured Continuation JSON on Truncated Reads (`server.py`)**:
  - When `read_file` truncates output, it appends a compact JSON continuation footer (`last_output_line`, `remaining_start_line`, `total_lines`) for deterministic pagination.
- **Full Declaration Line Ranges & Large-Diff Symbol Summary (`code_outline.py`, `server.py`)**:
  - `code_outline` outputs complete `Lstart-Lend` declaration spans (including multiline signatures).
  - Large unified diffs automatically prepend a `[SYMBOL SUMMARY]` header summarizing affected symbols.
- **Zero-Shell Deterministic Preflight & ASGI Hardening (`server.py`)**:
  - `inspect_project` performs zero-shell deterministic preflight checks (lockfiles/manifests, `.github/workflows`, Git dirty status) before any command execution.
  - Enforced constant-time `hmac.compare_digest` verification on `/mcp/<secret>` and a strict 16 MiB ASGI request body cap.

### Added — Activity Monitor Doctor & Zero-Restart Workspace Hot-Switch (Batch 2)
- **One-Click Environment Doctor (`GET /activity/doctor`, `static/activity.html`, `server.py`)**:
  - Localhost-only deterministic health check modal in `/activity` covering Python/venv runtime, default workspace accessibility & disk space, `.mcp_secret` / `.env` permissions (never reading values), CLI toolchain (`git`, `rg`, `node`, `cloudflared`, `gh`), macOS Seatbelt sandbox, runtime concurrency state, and headless watcher health (with secret redaction before truncation).
- **Zero-Restart Default Workspace Hot-Switch (`POST /activity/workspace`, `safety.py`, `skills_scanner.py`, `activity_monitor.py`, `project_memory.py`, `server.py`, `static/activity.html`)**:
  - Switch `LOCAL_MCP_WORKSPACE` live from `/activity` without restarting the server or rotating the Cloudflare tunnel URL, atomically refreshing `safety.py`, `skills_scanner.py`, `project_memory.py`, and `activity_monitor.py` for the active process and subsequent hot-restarts (cold restarts via `start.sh` restore `.env`).
  - Protected by strict localhost-only control-plane guardrails (`127.0.0.1` / `localhost` / `[::1]` only, `Content-Type: application/json` enforcement, blocking Cloudflare/proxy headers and cross-origin requests), conflict rejection (`409`) when background jobs, active file/repo/memory writes, or a pending restart are in progress, and path guardrails blocking relative paths, `BASE_DIR`, `HOME_DIR`, `/Users`, `/Volumes`, volume roots, and sensitive dot-directories (`~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.kube`, `~/.config`, `~/.claude`, `~/.gemini-local-mcp`).

## [v2.0.1] - 2026-12-10

### Added
- **Tampermonkey Auto-Approve for MCP Permission Dialogs (`scripts/gemini-mcp-auto-resume.user.js` v1.6.1)**:
  - Automatically clicks Gemini Web MCP tool-call permission prompts during active turns (including Chat mode with custom thinking levels), prioritizing **Always allow** (`始终允许` / `总是允许` / `一律允许` / `Always allow`), falling back to **Allow once** (`允许一次` / `Allow once`), and then **Allow** (`允许` / `Allow`).
  - Adds strict safety guards: scopes to the smallest modal or inline permission card (tail-sliced to avoid long-reply contamination), blocks unrelated browser/account prompts (delete chat, disconnect app, sign out, cookies, notifications, clipboard, camera, microphone, geolocation), supports split-span CJK labels & `aria-label` fallback, retries via a 4-second `WeakMap` cooldown, and adds an independent floating toggle pill (`自动允许：开 (N)` synced across tabs).
- **System Auto Light/Dark Theme for Activity Monitor (`static/activity.html`)**:
  - Upgraded the `/activity` header theme button to a 3-state cycle (**Auto / 跟随系统 → Light / 浅色 → Dark / 深色**), defaulting to `system` with real-time `prefers-color-scheme` tracking, cross-tab `storage` sync (including `localStorage.clear()`), and a synchronous `<head>` pre-paint script to eliminate FOUC in dark mode.

## [v2.0.0] - 2026-12-10

### Breaking Changes — Tool Consolidation (35 → 20 Default / 21 Opt-In)
- **High-Cohesion Tool Matrix with Strict Read/Write Separation (`server.py`)**:
  - Consolidated 35 overlapping MCP tools into **20 default tools** (21 when `MCP_ALLOW_GUI_SUDO=1`) while keeping high-frequency Read-Only (`readOnlyHint=True`) and Read-Write tools strictly separated so clients preserve silent auto-approval:
    - **`read_file`** (RO): Unified `read_file` + `batch_read_files` + `get_file_info` + `get_file_outline` via `mode="content"|"outline"|"info"` and `files` batch list (water-filling byte budget, per-item `mode`/`symbol`/negative `start_line`, plus top-5 `difflib` fuzzy symbol suggestions on miss).
    - **`search_files`** (RO): Unified `search_files` + `batch_search_files` + `search_and_read` via `mode="matches"|"files"|"symbols"` and `queries` batch list (all 3 modes supported in both single and batch queries).
    - **`edit_file`** (RW): Unified `edit_file` + `batch_edit_files` + `batch_edit_and_verify` via `edits` batch list (with top-level `path` as default) and `verify_command` + `verify_cwd` + `rollback_on_verify_fail` (pre-validates `command` permission, safety rules, and high-risk approval before modifying any file).
    - **`run_command`** (RW): Unified `run_command` + `batch_run_commands` + `start_background_command` via `commands` parallel pool, `background=True`, `interactive=True` (implies `background=True`), and `output_mode="auto"`.
    - **`wait_background_job`** (RO) & **`control_background_job`** (RW): Unified the 5 background-job management tools (`list`/`get`/`wait` in `wait_background_job`, `stop`/`input` in `control_background_job`).
    - **`skills`** (RO): Unified `list_skills` + `read_skill` (non-empty `name` reads; empty lists/searches).
    - **`read_project_memory`** (RO): Unified `list_project_memory` + `read_project_memory` (non-empty `memory_id` reads; empty lists/searches).
    - **`read_handoff`** (RO) & **`write_handoff`** (RW): Split `session_handoff` + `get_recent_handoff` cleanly by read/write boundary (`load`/`list`/`recent` vs. `save`/`clear`).
  - Enhanced **`inspect_project`** with lightweight counts of discovered Skills, project memories, and handoff snapshots so agents know in 1 call what context exists.

### Improved — Protocol-Native Routing & Open-Source Privacy Decoupling
- **MCP-Native Fast-Routing Guidance (`server.py`)**: Rewrote `SERVER_INSTRUCTIONS` and tool docstrings to embed parameter selection rules and v1→v2 mappings directly in the MCP protocol layer (no global `AGENTS.md` pollution for local agents).
- **Generic Environment Hooks (`local_subagent.py`, `sandbox_mac.py`, `headless_resume.py`, `scripts/*.mjs`, `.env.example`)**:
  - Decoupled all private CLI/profile references into generic opt-in environment hooks: `LOCAL_MCP_EXTERNAL_AI_CMD`, `LOCAL_MCP_EXTRA_PROTECTED_DIRS`, `LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR`, and `MCP_HEADLESS_CHROME_BIN`.
- **Activity Monitor Compatibility (`activity_monitor.py`)**: Added icons, clean labels, and action categories for all v2.0.0 tools while preserving full display compatibility for historical v1 tool names in `activity.jsonl`.

## [v1.17.0] - 2026-12-10

### Added — Task Efficiency & Parallel Execution Pack
- **`wait_background_job`（多任务长轮询等待，`server.py`）**：
  - 支持单次静默阻塞等待 1–6 个后台任务（`wait_for="any"` 任一完成立即唤醒，`wait_for="all"` 全部完成或超时返回；已完成的任务在 `any` 模式下 0s 立即返回），超时上限 80s 严格避开 Cloudflare Tunnel 100s 断连；完成后自动按 `digest` + 错误簇保真摘要返回，并复用 `_collect_bg_job_notifications` 透传盘中便签与其他后台卡死提醒。
- **`batch_run_commands`（并行命令池，`server.py`）**：
  - 单次调用可并发执行最多 6 条互不依赖的终端命令（`max_concurrency` 1–4，共享 85s 批次总截止时间与 36 KB 总预算），启动前统一完成权限、安全规则与串行高危审批校验，取消/超时自动终止进程组并回收子进程。
- **`search_and_read`（搜索并直读完整符号体，`server.py`）**：
  - 将「搜索 → 查大纲 → 读函数/类体」3 轮往返合并为 1 轮：按 AST/大纲自动映射命中行到最内层完整函数/类并去重，标注 `>` 命中行；大符号自动聚焦命中行窗口，非符号上下文窗口自动裁剪防重叠，严格执行单文件上限、单行截断与 32 KB 总字节硬帽。
- **`batch_edit_and_verify`（原子批量修改 + 立即校验，`server.py`）**：
  - 改文件前先预检编辑结构、命令权限、安全规则与高危审批，原子写入后立刻执行验证命令（如 `py_compile`/`pytest`/`swift build`）；支持 `rollback_on_verify_fail=True`，验证失败时按规范路径加锁并二次安全校验后自动回滚全部修改文件。
- **监控分类同步 (`activity_monitor.py`)**：为 4 个新工具补齐图标、中文标签与统计分类，避免 `batch_edit_and_verify` 重复计入文件编辑次数。

## [v1.16.0] - 2026-12-10

### Added & Improved
- **网页监控局域网可控、公网严格只读 (`remote_view.py`, `activity_monitor.py`, `server.py`, `static/activity.html`)**：
  - 手机在同一 Wi-Fi 下扫描「家里 Wi-Fi 局域网直连」二维码登录后，可在 `/activity` 直接切换权限模式、审批高危命令、回滚文件/检查点、发送盘中便签、开关沙箱与触发热重启（顶栏显示「局域网可控监控」）。
  - 公网 Cloudflare 隧道与公网 IP 访问继续保持严格只读（顶栏显示「公网只读监控」）；全链路实施通道绑定 Cookie（`expected_channel="lan"`）、私网 CIDR（RFC1918 + IPv6 ULA/Link-Local）+ `.local` 防 DNS Rebinding、代理头拦截（阻断 nginx/frp/ngrok 等本地反代）与同源 CSRF 校验，且 `/activity/mobile-access*` 密钥管理继续严格限定仅 Mac 本机 `127.0.0.1` 访问。
- **P0 — `run_command` 脱敏落盘 + 保真摘要 (`server.py`)**：
  - `raw` 超长或 `digest` 折叠/超长时，先经 `redact_secrets` 脱敏再以 `0600` + `O_NOFOLLOW` 写入 `~/.cache/web-ai-local-mcp/spill/`（`0700` 目录 + 自动清理超过 24 小时或 20 份旧日志）。
  - 返回「开头 + 去重错误簇（±1 行）+ 结尾」定额摘要（单行超长 JSON 自动退化为字符级首尾截断），并附落盘路径供 `read_file`/`search_files` 无损精查。
- **P1 — `read_file(symbol=...)` 符号直读与截断导航 (`server.py`)**：
  - 新增 `symbol` 可选参数支持 5 级严格优先级匹配（精确限定名 → 精确短名 → 忽略大小写限定名 → 忽略大小写短名 → 子串），多匹配返回脱敏候选列表。
  - 文件截断时展示全文件总行数与总大小，并自动附带「未读部分符号大纲」（上限 40 项 / 2500 字节）。
- **P2 — `search_files` / `batch_search_files` 上下文行 (`server.py`)**：
  - 新增 `context_lines`（0–5，批量查询支持单条覆盖），自动合并重叠区间、跨文件插入 `--`、块级原子写入防孤立上下文，并在 `max_results` 处保留最后一条命中的后置上下文；配 `24 KB` 单查询 / `48 KB` 批量硬帽。
- **P3 — `batch_read_files` 注水动态配额与 `batch_edit_files` 一次性汇总报错 (`server.py`)**：
  - `batch_read_files` 支持按 `symbol` 读取，采用注水配额 + 后续文件保留预算 + 单块硬帽，小文件余量自动流向大文件且前序大文件不会饿死后续小文件。
  - `batch_edit_files` 在保持全有或全无原子性的前提下，一次校验完所有文件并汇总全部失败项与最接近匹配提示。

## [v1.15.0] - 2026-12-10

### Changed
- **本地多模态工具升级为 `ask_local_ai` 并默认走 AI Studio 网页每日免费额度 (`local_subagent.py`, `server.py`, `activity_monitor.py`, `.env.example`)**：
  - 将原 `run_local_subagents` 重命名为更贴合日常视觉/文件分析场景的 `ask_local_ai`，新增单任务快捷入参 `prompt` + `files`（同时保留多任务 `tasks` 列表），默认 `sync_swarm_board=False` 避免看图时覆盖正在进行的 Swarm 看板。
  - 默认 `backend="aistudio_web"` 改为通过本地外部多模态 CLI 走 Google AI Studio 网页版每日免费额度池，**零 API 消耗**，并在子进程环境中自动剔除 `GOOGLE_AI_STUDIO_API_KEY` / `GEMINI_API_KEY` / `MCP_SECRET`；同时支持 `backend="aistudio_only"` 与显式 `backend="api"`。
  - 强化安全与稳定性护栏：全链路双检 `secrets_guard`、符号链接与非常规文件拦截、`\x00` 清洗、文本附件流式限长读取与 100 KB UTF-8 参数上限（附 `E2BIG` 友好提示）、单会话 `asyncio.Lock` 串行排队，以及 `TimeoutError` / `CancelledError` 统一进程组清理；`activity_monitor.py` 保留旧 `run_local_subagents` 映射兼容历史日志。

### Fixed & Polished
- **`/activity` 宽屏顶栏与设置弹窗排版优化 (`static/activity.html`)**：宽屏下采用两栏停靠与全宽网格对齐，权限切换栏移至分隔线下方，修复窄屏设置弹窗溢出。
- **油猴自动续接脚本升级至 `v1.5.1` (`scripts/gemini-mcp-auto-resume.user.js`)**：修复点击自动 `@` 胶囊按钮时抢占输入框焦点的问题，并增强多标签页状态同步。

## [v1.14.0] - 2026-12-10

### Added
- **低内存无头守护与 3 分钟空闲自动退出 (`scripts/headless-resume-worker.mjs`, `headless_resume.py`)**：
  - 为无头 Chrome 启用低内存参数（禁用 GPU/扩展/翻译、限制渲染进程数与 V8 堆上限）、CDP 拦截图片/字体/音视频加载，并在空闲满 3 分钟后通过串行队列自动关闭无头进程释放内存；支持非 macOS 平台自动发现 `chrome-headless-shell`。
  - 巡检新增阶梯退避（连续空闲后逐步拉长至 45 秒与 240 秒），并在油猴脚本发送新消息或进入生成态时通过 `reset_backoff` 立即恢复高频巡检。
- **多账号邮箱自动路由与油猴脚本 `v1.5.0` (`scripts/gemini-mcp-auto-resume.user.js`, `server.py`, `headless_resume.py`)**：
  - 油猴脚本仅从顶部账号栏识别当前登录的 Google 邮箱并随注册/触发上报，后端按邮箱自动匹配绑定 `acct-*` 无头配置；遇到未配置无头账号的邮箱时明确标记 `unregistered_account` 而不再静默回落默认账号。
- **`/activity` 监控页升级 (`static/activity.html`, `sandbox_mac.py`, `hooks_engine.py`, `remote_view.py`)**：
  - 数据面板各板块开关与筛选模式持久化到 `localStorage`，刷新或热更新不再重置；「盘中便签」纳入菜单栏可自定义显隐，并优化窄屏排版让灰色说明文字完整展示。
  - 优化主区层级与响应式观感：「筛选与搜索」移至「项目」下方与「现在在做什么」上方并升级为分段胶囊样式，「运行中后台任务」移至「现在在做什么」下方，深色模式同步适配。
  - 登录窗口运行中时显示醒目 `Cmd+Q` 彻底退出提示条，会话列表新增 `[account_id]` 前缀。
  - 集成手机端只读监控分享链接、macOS 原生 Seatbelt 沙箱开关（`sandbox-exec`）与零噪音改后语法校验 / `.mcp-rules.json` 路径规则引擎。
- **中英双语文档同步到 `v1.14.0` (`README.md`, `README.zh-CN.md`)**：
  - 新增「全新安装」与「老用户升级配齐多账号无头续接」两段可一键复制给 AI Agent 的配置提示词，并补齐多账号无头续接、手机只读监控、macOS 沙箱与工具全表说明。

### Fixed
- **macOS 钥匙串隔离与防误清 Cookie 护栏 (`scripts/headless-resume-worker.mjs`)**：
  - macOS 默认继续使用本机 `Google Chrome --headless=new` 以复用 `Chrome Safe Storage` 钥匙串（避免 `chrome-headless-shell` 读 `Chromium Safe Storage` 导致无法解密登录态）；`injectCookiesIntoBrowser` 写入前强制校验源配置包含非空、未过期、归属 `google.com` 的登录态 Cookie，杜绝清空已有登录配置。

## [v1.13.0] - 2026-12-09

### Added
- **本地监控页交互式提问工具 (`ask_user_question`)**：
  - 新增 `interactive_handoff.py` 与 MCP 工具 `ask_user_question`，支持通过 `/activity` 实时监控页向用户发起单选、多选或自由输入的交互式提问，并附带 macOS `osascript` 桌面通知与精确倒计时。
  - 在 `server.py` 新增 `POST /activity/question-answer` 路由并在 `/activity/events` 中推送 `pending_questions` 队列；`activity_monitor.py` 采用按卡片增量 DOM 更新与中文输入法 `isComposing` 保护，多条提问并存时互不打断输入。
- **跨账号 / 跨窗口会话接力工具 (`session_handoff`)**：
  - 新增 MCP 工具 `session_handoff`（支持 `save`、`load`、`list`、`clear`），将任务目标、已完成/待办项、修改文件列表、Swarm 看板进度与安全采集的 Git 状态持久化至 `~/.gemini-local-mcp/session_handoff.json`，并可选同步导出项目根目录 `ACTIVE_SESSIONS.md`。

### Fixed & Hardened
- **多轮自动审查与安全收敛**：
  - `safety.py`：完善引号感知 `_split_top_level_segments` 与 `_scan_cmd_sub`，拦截嵌套命令替换中的高危操作并放行引号内管道及 `git rebase --abort/--continue`。
  - `local_subagent.py`：改用唯一临时文件路径、独立进程组 `os.killpg` 清理、初始化超时关闭客户端、`account_status != AVAILABLE` 判定及非空 `TimeoutError` 错误信息。
  - `scripts/gemini-mcp-auto-resume.user.js` 升级至 `v1.1.0`：仅匹配回复末行独立 `[NEED_MCP_RESUME]` 标记，增加 2 轮去抖、草稿保护、SPA 延迟渲染追踪，以及 Mac `Command + H` 隐藏 Chrome 窗口与后台标签页下的 `MutationObserver` + `visibilitychange` 兼容。
  - `interactive_handoff.py` & `server.py`：补齐 `session_handoff` 写/清权限锁校验、全路径符号链接与受保护文件拦截、跨进程 `fcntl.flock` 文件锁、`git -c` 安全只读参数及入参类型归一化。

## [v1.12.0] - 2026-12-09

### Added
- **三层组合方案解决子代理唤醒回合丢失本地 MCP 通道**：
  - **第一层前端自动续接脚本 (`scripts/gemini-mcp-auto-resume.user.js`)**：监听 `gemini.google.com` 回复末尾的 `[NEED_MCP_RESUME]` 握手标记，自动触发 `@Web AI Local MCP` 应用选择、填入 `继续` 并发送，内置右下角开关状态胶囊、指纹去重、冷却期与连续触发上限；同步在 `server.py` 新增仅限本机访问的一键安装路由 `GET /scripts/gemini-mcp-auto-resume.user.js`。
  - **第二层协议级指令增强 (`server.py`)**：强化 `SERVER_INSTRUCTIONS`，引导跨轮保持 `Web AI Local MCP` 活跃、丢失通道时输出 `[NEED_MCP_RESUME]`，并优先调用 `run_local_subagents` 进行同回合并发子代理调度。
  - **第三层本地并发子代理通道 (`local_subagent.py` + `run_local_subagents`)**：新增只读工具 `run_local_subagents`，通过 CDP 从独立无头 Chrome 账号配置（如 `acct-2`）提取完整 `.google.com` / `gemini.google.com` Cookie 并并发调度最多 5 个临时子代理，纯消耗网页订阅额度，不调用 API Key，与主会话完全隔离；自动同步状态到 `/activity` Swarm 看板并在 `secrets_guard.py` 保护 `~/.gemini-local-mcp/web_fallback_cookies.json`。

## [v1.11.1] - 2026-12-09

### Fixed
- **Shell 高危命令与安全解析深度加固 (`safety.py`)**：
  - 完整重构引号感知分词器、嵌套命令替换、算术展开 `$((...))` / 独立 `((...))`、参数展开 `${...}`、Heredoc、POSIX 续行折叠与交互式 stdin 上下文状态机。
  - 修复 `case`、`[[ ... ]]`、`for`/`select`、`time`、`coproc`/`function`/`repeat`、extglob `!(...)`、显式 `0<` 重定向、`sh -c -` 选项终止符、`env -S` 拆分转义及 GNU `getopt_long` 长选项前缀在边界组合下的高危命令绕过问题，同时保持常见安全算术与常规开发命令零误报。
- **`/activity` 窄屏排版与权限锁并发状态修复 (`activity_monitor.py`)**：
  - 优化 `<= 760px` 窄屏下面板标题栏换行与间距布局，消除按钮挤压与文字截断。
  - 为 `setPermissionMode` 与 `fetchEvents` 引入切换计数与版本号同步状态机，防止权限模式切换瞬间被旧轮询响应回滚。
- **交互式后台任务与审批流稳定性修复 (`server.py`)**：
  - 加固 `send_job_input` 跨行缓冲、管道写入与高危确认超时处理，修复流式输出和文件操作边界异常。

## [v1.11.0] - 2026-12-09

### Added
- **Agent 读改提效三件套**：
  - `read_file` 支持负数 `start_line` 倒序读取文件末尾行，例如 `start_line=-80` 直接读取最后 80 行。
  - 新增只读工具 `get_file_info`，返回文件体积、修改时间、总行数、换行符风格、编码及二进制判定。
  - 新增零依赖只读工具 `get_file_outline` 及 `code_outline.py` 模块，Python 采用标准库 `ast`，Swift、TypeScript、JavaScript、Go、Rust、Markdown 采用轻量解析提取符号与起止行号，支持 `max_symbols` 截断。
  - `edit_file` 与 `batch_edit_files` 新增可选参数 `expected_replacements`、`start_line`、`end_line`，支持行号范围限定并在命中数不符时直接拒绝。
- **命令执行增强**：
  - `run_command` 新增 `auto_background` 参数，超时不强杀子进程并无缝转为后台任务返回 `job_id`。
  - `run_command` 新增 `output_mode="digest"` 摘要模式，针对 `xcodebuild`、`swift test`、`pytest`、`npm test` 折叠编译噪音，只保留错误、警告与失败摘要。
  - `start_background_command` 新增 `interactive=True` 保留标准输入管道，配套新增 `send_job_input` 向交互式后台任务写入输入。
- **`/activity` 实时智能摘要、高危命令确认与全板块默认收起**：
  - 顶部新增实时「现在在做什么」智能摘要卡，基于最近 10 分钟活跃日志零延迟判定当前阶段、改动文件、增删行数、后台任务与 Swarm 进度，并优先高亮可点击跳转的异常信号。
  - 权限锁升级为四档并整合高危确认模式：「全权限」全自动放行读写与全部命令，「高危确认」仅对 `git push`、`git reset --hard`、`rm`、删分支等高危命令弹出顶部确认卡片并带超时自动拒绝，「仅改代码」禁止命令，「只读锁」仅允许读取。
  - 优化 `/activity` 顶栏交互与窄屏层级：权限锁与视图筛选标签采用不同视觉形态避免误点，主题与快捷按钮增加边框底色，热重启成功 Toast 移至顶部居中醒目展示，窄屏展开菜单按「权限控制 / 快捷操作 / 筛选与搜索 / 数据面板 / 项目」分层排版。
  - 主活动流、变更统计、耗时与高频工具、输出产物、Swarm 协作板及实时摘要卡统一支持默认收起与手动展开，状态持久化至 `localStorage`。

### Fixed
- **底座安全与稳定性加固**：
  - 补全 `activity_restart_server` 热重启语法预检，覆盖 `server.py`、`activity_monitor.py`、`skills_scanner.py`、`safety.py`、`secrets_guard.py`、`project_memory.py` 与 `code_outline.py`。
  - `_perform_rollback_sync` 新增祖先目录符号链接递归检查，并在快照中记录规范解析路径，防止通过父目录符号链接逃逸回滚。
  - `run_command` 改用有界流式输出缓冲替代无上限 `proc.communicate()`，避免大输出触发内存尖峰。
  - 修复 `_read_file_sync` 与 `_search_files_sync` 无条件记录 `status="ok"` 的问题，失败与拦截记录现可正确进入「仅报错」筛选。
  - 修复 `_write_file_sync` 与 `_edit_file_sync` 在释放文件锁后才登记回滚快照的竞态问题，确保并发写入下 `after_sha256` 顺序一致。
  - `get_background_job` 与 `list_background_jobs` 的磁盘日志读写与事件记录迁移至工作线程，避免阻塞 asyncio 事件循环。
  - 修复 `archive_old_logs_locked` 异常重试可能产生重复归档行的问题，改为读取去重后原子替换。
  - 为 `list_files`、`read_file`、`search_files`、`list_background_jobs` 及记忆工具补齐 `session_id`、`client_name` 透传与后台任务完成通知。
  - `_edit_file_sync` 与 `_batch_edit_files_sync` 新增二进制文件与非 UTF-8 拦截，防止静默损坏二进制内容。

## [v1.10.2] - 2026-12-09

### Improved
- **深色模式高对比度升级**：大幅提升 `/activity` 监控页深色主题的主文字、次要说明、时间戳、搜索占位符、未激活按钮及卡片边框对比度，调整深色模式字体渲染与卡片层级，让白色文字与暗色背景的区分更清晰锐利。
- **窄分屏顶栏可折叠收起**：当浏览器分屏窗口宽度 `<= 720px` 时，监控页顶部的权限锁、搜索栏、面板切换与项目筛选栏默认收纳至顶栏右侧的紧凑菜单图标中，仅保留单行极简标题栏，释放大片垂直预览空间；若当前处于筛选、搜索、暂停或非全权限状态，菜单图标右上角会显示小圆点提醒，按 `Esc` 或再次点击即可收起。

### Fixed
- **修复窄屏下协作板与统计面板提示文字被截断**：为 `.panel-card` 内的提示说明取消强制单行不换行并启用自动折行，解决窄分屏下 Swarm 协作板等面板小字超出右边界显示不全的问题。
- **补齐工具中文标签**：为监控页事件卡片补齐 `batch_edit_files`「批量修改」、`worktree_manage`「隔离分支」、`swarm_board`「Swarm 协作板」与 `hot_restart`「服务热重启」的中文标签映射。

## [v1.10.1] - 2026-12-08

### Fixed
- **修复热重启缺少成功与失败反馈**：`/health` 与 `/activity/events` 新增返回 `version` 与 `boot_id`，监控页顶栏实时展示当前版本号；点击「重启服务」新增非阻塞浮动 Toast 提示，探测到新进程 `boot_id` 后自动刷新页面并在刷新后弹出绿色「服务已热重启成功 · vX.Y.Z」确认，失败或超时则弹出醒目红色错误提示；`/activity/restart` 重启前语法预检同步覆盖 `server.py`、`activity_monitor.py` 与 `skills_scanner.py`。
- **细节安全加固**：`batch_edit_files` 改为严格 UTF-8 解码，遇到非 UTF-8 文件直接取消整批修改以防静默乱码；收紧 `_GIT_REF_RE` 正则禁止前导 `-`。

### Improved
- **监控页空闲轮询 O(1) 缓存**：`activity_monitor.py` 引入状态版本号 `_STATE_VERSION` 与快照缓存 `_SNAPSHOT_CACHE`，当无新事件、改名或回滚发生时，`/activity/events` 每 2 秒轮询直接命中缓存，避免重复复制事件与重算统计。
- **Agent 端编辑与速览提效**：`edit_file` 与 `batch_edit_files` 在 `old_text` 未匹配时自动定位并附上最接近行号与上下文片段（自动脱敏），减少无效重读轮次；`inspect_project` 头部新增返回当前 MCP 版本号与实时权限模式。

## [v1.10.0] - 2026-12-08

### Added
- **零外部 CLI 依赖原生 Swarm 协作工具集**：
  - `batch_edit_files`：单次原子批量修改最多 8 处跨文件编辑，按规范路径排序加锁防死锁，全量内存校验通过后才落盘，写盘中途出错自动回滚，并为每个修改文件生成独立的一键撤销快照。
  - `worktree_manage`：安全的 Git Worktree 隔离管理工具，支持只读 `list` / `diff` 与需编辑权限的 `create` / `merge` / `remove`，严格限定在 `<repo_parent>/.web-ai-worktrees/` 与 `swarm/<name>` 分支范围，合并冲突时自动 `merge --abort` 保持主仓库干净。
  - `swarm_board` 与监控页「Swarm 协作板」面板：内置轻量共享任务板与追加式消息板，`status` 只读、`init` / `update_task` / `post` / `clear` 需编辑权限，在 `/activity` 顶部可一键展开实时查看任务分工、状态进度与 `@mention` 协作流。
  - 内置 `swarm-mode` Skill：`skills/swarm-mode/SKILL.md` 随仓库内置并由 `skills_scanner.py` 自动发现，提供 Coordinator 分工、并行子代理、原子落盘与独立 `@verifier` 审查的标准工作流。

### Fixed
- **修复 `/activity` 窄屏显示错位**：修复窄分屏下事件卡片 `.card-head` 右侧挤压左侧导致文件名竖排折行的问题，修复「耗时与高频工具」面板在窄屏下溢出 `.panel-card` 右边界的问题，并补充 `hot_restart` 的中文标签「服务热重启」。

## [v1.9.0] - 2026-12-08

### Added
- **实时三档权限锁与拦截审计**：新增 `LOCAL_MCP_PERMISSION_MODE` 与本机同源保护路由 `POST /activity/permission`，支持在监控页顶栏无需重启实时切换「全权限」「仅改代码」「只读锁」三档模式。`仅改代码` 拦截所有终端命令，`只读锁` 拦截所有写文件、保存记忆与命令操作；每次拦截均会在监控页记录醒目的红色「已拦截」审计卡片。
- **网页端提速聚合三件套**：
  - `inspect_project`：单次调用返回项目技术栈标识、Git 分支与未提交改动摘要、精简目录树、规范文档入口与近期项目记忆标题。
  - `batch_search_files`：单轮最多并发 8 组关键词或正则搜索，支持字符串或精细参数对象，内置 48 KB 输出上限。
  - `batch_read_files`：单轮最多同时读取 6 个文件或行区间，自动按总字节预算均衡分配。

## [v1.8.1] - 2026-12-08

### Fixed
- **修复品牌图标 `assets/icon.png` 缩放偏移与缓存未刷新问题**：改用 4× 超采样纯 RGBA 渲染生成满版 128×128 透明圆角 PNG，彻底消除旧版 Quick Look 缩略图导致的左上角缩印白底问题；监控页顶部品牌 Logo 改为内联高清矢量 SVG，并为 `/favicon.png` 链接增加版本参数打破浏览器旧缓存。

### Improved
- **深色模式视觉精修**：将监控页深色主题重构为中性曜石黑与哑光锌灰层级，加入顶部柔和靛紫环境光、卡片顶部极细高光、更克制的语义徽章与柔和翡翠/玫红 Diff 配色，并启用等宽数字对齐。

## [v1.8.0] - 2026-12-08

### Added
- **单次改动一键回滚**：`edit_file` 与 `write_file` 在内存中保存有界（最多 80 条、单文件上限 2 MB、不落盘）的修改前快照与内容 SHA-256；新增本机同源保护路由 `POST /activity/rollback`，在监控页单条改动卡片上可直接点击「撤销改动」恢复修改前内容或删除新建文件，若文件后续又被修改过会先返回 `409` 提示二次确认。
- **模拟器一键截图质检工具 (`capture_simulator`)**：新增 macOS iOS 模拟器专用工具，单次调用即可通过 `xcrun simctl io <device> screenshot` 截取当前运行中的模拟器画面（自动清理临时截图历史，上限保留 20 张）并直接走 `read_image` + `LOCAL_MCP_VISION_CMD` 返回原图与视觉核验报告。
- **会话耗时与高频工具面板**：为核心读写、搜索、命令、图片与回滚工具补充毫秒级耗时统计 `duration_ms`，在 `/activity/events` 中返回 `tool_metrics`（累计耗时、高频工具排行与 Top 6 最慢操作），并在监控页新增「耗时与工具」面板与事件耗时标签。

### Improved
- **监控页 `/activity` 现代视觉重构**：全面改版为浅色暖白陶瓷底配深石墨与靛紫高亮的现代开发者界面，内置一键切换低饱和哑光深色主题；将界面按钮与标签图标统一替换为细线条矢量 SVG，升级顶部工具栏、分段筛选器、指标面板与红绿 Diff 对比视图。

## [v1.7.8] - 2026-12-08

### Changed
- **品牌图标视觉升级**：重新设计 `assets/icon.svg` 与 `assets/icon.png`（128×128），采用暖白陶瓷圆角底配深石墨终端尖括号与靛紫渐变四芒星，在小尺寸 Favicon 与监控页标签栏中辨识度更高；同步新增 `/apple-touch-icon.png` 图标路由。

## [v1.7.7] - 2026-12-08

### Added
- **不断隧道原地热重启**：新增本机同源保护路由 `POST /activity/restart` 与 `/activity` 监控页顶部「重启服务」按钮。触发后在保持相同 PID 与 `cloudflared` 隧道在线的前提下通过 `os.execv` 原地热重启 Python MCP 服务（2 秒加载最新代码，无需重新复制隧道地址）；若存在运行中的后台任务，先返回 `409` 由页面弹窗二次确认后再执行。

## [v1.7.6] - 2026-12-08

### Improved
- **后台长短任务自动分类与省上下文轮询**：新增 `_classify_bg_job_profile`，自动将 `xcodebuild`、`swift test`/`swift build`、`xcrun simctl`/`devicectl`、`pytest`、`cargo`、`gradle`、`docker build` 等重型命令归为「长耗时构建/测试」（默认单次等待 `45s`、静默告警放宽至 `360s`、运行中仅回最新 `25` 行精简日志），其他常规命令归为「常规后台任务」（默认单次等待 `25s`、静默告警 `180s`、运行中回最新 `35` 行）；所有任务提前结束均立即唤醒返回，结束后返回完整 `80` 行尾日志，并将单次等待上限收敛至 `50s` 以避开网页端超时。

## [v1.7.5] - 2026-12-08

### Improved
- **主动沉淀项目记忆与本地 Git 自动隔离**：在 `SERVER_INSTRUCTIONS` 补充主动调用 `save_project_memory` 的触发时机（解决非平凡 Bug、踩到环境或第三方工具怪癖、敲定关键架构决策后记录精简卡片，不记流水账与密钥）；`save_memory_entry` 写入 `.web-ai-memory/` 时自动将其登记到仓库本地 `.git/info/exclude`（兼容常规仓库与 Git worktree），在不污染项目 `.gitignore` 的前提下防止本地踩坑笔记被误推送到公开仓库。

## [v1.7.4] - 2026-12-08

### Improved
- **多行命令日志智能摘要增强**：`_summarize_command` 新增识别未闭合引号内联脚本（如 `bash -c '`、`swift -e '`、`python3 -c '`）、Shell 序言与变量赋值/`cd` 首行（如 `set -e`、`set -eo pipefail`、`PY=...`）、循环控制头（如 `for ...; do`）以及 heredoc 内孤立符号行（如 `{`），自动向下提取首条有效注释或核心命令并拼接 `\` 续行。
- **MCP 图标优先级调整**：`_build_server_icons` 将公开 HTTPS PNG 图标置于首位、`data:image/png;base64` 作为次位兜底，提升不同 Web MCP 客户端的图标兼容性。

## [v1.7.3] - 2026-12-08

### Changed
- **放宽 `read_image` 默认免压缩阈值**：默认 `max_dimension` 从 `1280` 提高到 `2560`（允许上限提升至 `4096`），文件体积不超过 `2 MB` 且长边不超过 `2560` 像素的图片直接原图返回不再缩放；macOS 下超过 `2 MB` 但长边未超限时仅执行阶梯质量 JPEG 压缩（82 → 65 → 50）而不放大像素尺寸。

## [v1.7.2] - 2026-12-07

### Fixed
- **视觉代理桥串行化、PNG 自动转 JPEG 与详情日志**：将 `LOCAL_MCP_VISION_CMD` 并发信号量收紧为 1，避免多路并行调用无头 Chrome 视觉 CLI 时抢占调试端口；macOS 下向视觉桥传递 PNG 截图前自动通过 `sips` 转为临时 JPEG（保留原 `ImageContent` 透明通道），解决部分网页端上传 PNG 失败的问题；同时将视觉核验报告与桥接失败详情写入 `read_image` 活动记录 `detail`，方便在 `/activity` 监控页直接展开排查。

## [v1.7.1] - 2026-12-07

### Added
- **专属 MCP 品牌图标与站点 Favicon**：新增 `assets/icon.svg` 与 `assets/icon.png`（128×128），通过 MCP 标准 `icons`（同时提供 GitHub 永久 PNG 地址与内联 Data URI）、`description` 与 `website_url` 暴露给客户端，并新增 `/favicon.ico` 与 `/favicon.png` 路由及监控页 `/activity` 标签页图标，修复网页端 `@` 提及自定义 MCP 时的破损占位图标。

## [v1.7.0] - 2026-12-07

### Added
- **可插拔本地视觉代理桥 (`LOCAL_MCP_VISION_CMD`)**：为 `read_image` 新增可选 `question` 参数；在 `.env` 配置 `LOCAL_MCP_VISION_CMD`（支持 `{image}` 与 `{prompt}` 占位符，全程 `shlex.split` + `shell=False` 无注入执行，支持 JSON `{"ok": true, "text": "..."}` 与纯文本输出，自动脱敏）后，即使在会丢弃 MCP `ImageContent` 的网页端客户端（如 Gemini 网页版）中，AI 调用 `read_image` 也能直接获取本地视觉模型返回的界面质检报告；开启后 `SERVER_INSTRUCTIONS` 自动告知客户端该能力。

## [v1.6.4] - 2026-12-07

### Improved
- **命令日志智能摘要**：`run_command`、`start_background_command`、`list_background_jobs` 与 `run_admin_command` 统一改用 `_summarize_command`，自动拼接 `\` 续行命令（如多行 `git add \`）并提取 `<< 'EOF'` heredoc 脚本的首行注释或有效代码，避免终端与 `/activity` 列表出现一连串相同的 `python3 - << 'EOF'` 或 `git add \`。
- **放宽后台任务默认卡死静默阈值**：`MCP_BG_STALL_SECONDS` 默认值由 90 秒调整为 180 秒（3 分钟），更好适配 `xcodebuild` 链接与冷启动阶段。

## [v1.6.3] - 2026-12-07

### Improved
- **后台任务顺路通知与卡死无输出告警**：启动后台长任务后，AI 可直接继续并行处理其他独立读写任务，无需原地空等；当后台任务结束、异常退出或连续静默无新日志输出达到阈值（默认 90 秒，可用 `MCP_BG_STALL_SECONDS` 调整）时，后续任意工具返回末尾自动附带一次性提醒。
- **监控页 `/activity` 后台任务体验升级**：顶部「运行中后台任务」耗时改为客户端每秒平滑跳动；下方历史列表中同一 `job_id` 的多次正常 `get_background_job` 查询自动折叠为最新一条并标注已查询次数。

## [v1.6.2] - 2026-12-07

### Improved
- **终端实时日志默认输出全部操作**：除编辑、写入与命令执行外，`read_file`、`list_files`、`search_files`、`read_image`、`list_skills`、`read_skill`、`list_project_memory`、`read_project_memory`、`get_background_job` 等只读操作与报错现均默认实时播报到终端窗口；如需恢复仅看改动与报错，可在 `.env` 中设置 `MCP_TERMINAL_LOG_ALL=0`。

## [v1.6.1] - 2026-12-06

### Improved
- **监控页 `/activity` UI 全面打磨**：
  - 全面移除 `999px` 大圆弧胶囊样式，改为 `6px` 利落圆角矩形，修复后台任务条「停止」按钮与长文件名卡片竖向折行挤压变形的问题。
  - **变更统计改为 Git 风格代码行增删聚合**：统计面板汇总全局与单文件的 `+新增行 / -删除行`（兼容 `edit_file`、`write_file` 覆写 Diff 与新建文件行数），替代原先的操作次数展示。
  - **拆分两个独立卡片板块**：顶部提供独立的「📊 变更统计」与「📦 输出产物」开关，分别渲染到独立卡片容器中互不干扰。
  - **顶部工具栏层级重构**：重构为三层清晰布局（顶行标题与轻量辅助操作；中行分段筛选控件、搜索框与面板开关；底行矩形项目标签）。

## [v1.6.0] - 2026-12-06

### Added
- **监控页 `/activity` 变更统计面板**：新增可折叠变更统计条（总操作、文件改动、涉及文件、执行命令、报错）与近 300 条高频修改文件榜，单次加锁一致快照，点击文件名直接筛选历史 Diff。
- **输出产物清单与本机一键定位文件夹**：汇总输出产物与高频文件，新增仅限本机同源 POST 的 `/activity/reveal` 路由，校验历史白名单、严格 MIME essence、符号链接与绝对路径后调用系统原生文件管理器高亮定位（macOS `open -R` / Windows `explorer /select,` / Linux `xdg-open`）。
- **隔离密钥注入与全出口自动脱敏 (`secrets_guard.py`)**：支持 `.env.secrets` / `LOCAL_MCP_SECRETS_FILE` 仅注入命令子进程（拦截 `PATH`/`DYLD_*`/`LD_*` 等系统变量），全面禁止读写/搜索 `.env.secrets` 与 `.mcp_secret`（含大小写变体与硬链接），单遍正则自动脱敏明文、URL、Base64 与 JSON 转义形式。
- **Windows 跨平台完整兼容**：新增 `start.bat` 与 `start.ps1` 一键启动脚本（PowerShell 5.1 兼容、禁用系统代理健康检查、UTF-8 编码、进程树清理）；`server.py` 与 `safety.py` 补齐 PowerShell 执行、进程树终止、顺序无关的 Windows 递归删除护栏及扩展路径/UNC 保护。
- **标准 MCP Resources 暴露**：新增 `local-mcp://rules/index`、`local-mcp://skills/index`、`local-mcp://skills/{skill_name}` 与 `local-mcp://memory/{project_name}` 标准资源端点。

## [v1.5.0] - 2026-12-06

### Added
- **多 Agent 项目记忆自动发现 (`project_memory.py`)**：自动兼容读取项目本地 `.web-ai-memory`、`.ai-memory`、`MEMORY.md`、`memory-bank`、Claude Code 外部项目记忆目录 `~/.claude/projects/<编码路径>/memory`、Antigravity 知识库与脑图文档、Cursor `.cursor/memory` 与 `.cursor/rules/*.mdc`、Trae、Qoder、ZCode、Cline、Roo、Codex、Windsurf 及 `.env` 自定义 `LOCAL_MCP_MEMORY_DIRS`。
- **3 个按需记忆工具**：新增 `list_project_memory`（精简索引与多词/标签检索，不撑爆上下文）、`read_project_memory`（单条正文上限 32 KB，防符号链接跟随）与 `save_project_memory`（原子写入 `.web-ai-memory/`，不覆盖其他 Agent 内部目录）。
- **首次进入项目自动提醒**：`list_files` / `read_file` 首次触达项目时，除规范文档外同步提示该项目已积累的跨会话记忆条数。
- **安全加固**：完善受保护路径校验、目录与文件级符号链接逃逸防护、YAML Frontmatter 反斜杠与行分隔符安全转义、坏软链容错排序与 Antigravity 词边界精准匹配。

## [v1.4.3] - 2026-12-06

### Improved
- **流式大文件读取与边遍历边匹配搜索**：`read_file` 改为逐行流式读取，不再将整个大文件一次加载到内存；`search_files` 改为边遍历目录边流式匹配，达到 `max_results` 时立即提前返回。
- **后台任务并发上限与日志短保留窗口**：`start_background_command` 限制最多同时运行 10 个后台任务；`_prune_old_bg_jobs` 为刚结束的任务保留 60 秒日志读取窗口，并清理冗余 `log_fp` 死代码。
- **文档对齐**：`SECURITY.md` 补充 `/activity/bg-jobs/stop` 本机同源路由说明。

## [v1.4.2] - 2026-12-06

### Added & Fixed
- **修复多端/子目录项目在监控页被拆成两个分组的问题**：`_infer_project_key` 改为在工作区内**自顶向下**优先匹配最外层 `.git` / `AGENTS.md` / `GEMINI.md` / `CLAUDE.md`，解决 `Project/iOS/*.xcodeproj` 被错分成 `iOS` 与 `Project` 两个分组的问题，同时继续兼容 `Category/Project/.git` 嵌套结构。
- **监控页 `/activity` 四项交互升级**：新增顶部实时关键词搜索框、「只看报错」快捷筛选按钮、「全部收起」按钮，以及运行中后台长任务实时状态条与一键停止按钮（严格仅限本机同源 POST）。

## [v1.4.1] - 2026-12-06

### Added
- **全局规则通配探测与首次进入项目自动提醒读规则**：支持 `.env` 配置 `LOCAL_MCP_RULE_FILES` 自定义规则文件，默认自动探测用户主目录下的 `AGENTS*.md`、`CLAUDE*.md`、`GEMINI*.md`；网页版 AI 首次调用 `list_files` 或 `read_file` 接触某个项目目录时，自动在返回末尾附带一行规范文档路径提醒。

### Security & Bug Fixes
- **修复并发文件写竞态**：为 `write_file` 与 `edit_file` 增加按文件路径粒度的互斥锁与同目录临时文件 + `os.replace` 原子写，`overwrite=False` 采用 `os.O_CREAT | os.O_EXCL` 防 TOCTOU 竞态。
- **修复日志归档阻塞与异常处理**：将 `/activity/events`、`/activity/rename` 及异步工具日志调用移入 `asyncio.to_thread`；先成功落盘再更新 `_LAST_ARCHIVE_DAY`，原子创建 `0600` `.jsonl.gz`，并在 `finally` 中清理 `.tmp`。
- **加固 `safety.py` 危险删除护栏**：拦截系统目录通配符删除如 `rm -rf /Library/*`，剥离前导子 Shell 符号如 `(rm -rf ~)`，并拦截 `find ... -delete` 与 `xargs rm -rf`。
- **修复 `start.sh` 桌面软链解析、日志轮转与依赖检查**：兼容 macOS Bash 3.2 逐级解析软链真实目录；`tail -n 0 -f` 改为 `tail -n 0 -F` 适配日志轮转；前置校验 Python 3.10+ 与 `import mcp` 防止残缺 `.venv`；启动 `cloudflared` 时显式豁免回环代理 `NO_PROXY=127.0.0.1,localhost`。
- **修复 `read_image` 破坏透明 PNG 问题**：先用 `sips` 检查尺寸与 Alpha 通道，含透明通道的 PNG 优先保持 PNG 格式，仅在超 2 MB 时回退 JPEG。
- **修复 `list_skills` 多词搜索、`read_skill` 跨目录支持、`stop_background_job` 状态准确性、`get_recent_handoff` 跨项目隔离与 `run_admin_command` 行数/控制字符校验**。

## [v1.4.0] - 2026-12-06

### Added
- **看本地图片 (`read_image`)**：支持读取本地 PNG/JPG/WebP/GIF（如模拟器截图、设计稿、PPT 预览），macOS 下自动通过原生 `sips` 缩放压缩后以 MCP `ImageContent` 返回，零额外 Python 依赖。
- **后台长任务闭环 (`list_background_jobs` & `stop_background_job`)**：支持查看所有后台任务及一键终止跑偏/卡住的后台进程组。
- **通用交接上下文 (`get_recent_handoff`)**：优先读取项目内 `HANDOFF.md` 与 `git status`/`log`，若本机存在 `~/.gemini/antigravity/brain/` 则自动附带最近更新的 3 份计划文档。
- **按需技能路由与通用多 Agent 技能发现**：
  - 支持 `.env` 配置 `LOCAL_MCP_SKILL_DIRS` 自定义技能目录，自动探测 `~/.agents/skills`、`~/.claude/skills`、`~/.codex/skills`、`~/.cursor/skills`、`~/.gemini/...` 与 `AGENTS.md`/`CLAUDE.md`/`GEMINI.md`；
  - `list_skills` 未传 `query` 时默认返回精简索引（上限 25 条），大幅节省上下文 Token，按需传 `query` 精准检索。
- **全工具异步化 & 30 天前日志按天自动 gzip 压缩归档**：全部 14+ 工具均通过 `asyncio.to_thread` 异步非阻塞执行，超过 30 天的 `activity.jsonl` 自动按天压入 `logs/archive/YYYY-MM-DD.jsonl.gz`。
- **中英双语文档与一键 AI Agent 安装提示词**：默认英文 `README.md` + 中文 `README.zh-CN.md`，明确临时隧道安全定位及通用场景（写代码、本地做 PPT/文档、调用本机飞书/GitHub 等 CLI）。

## [v1.3.1] - 2026-12-05

### Security & Bug Fixes
- **修复 `start.sh` 在 macOS 默认 Bash 3.2 下的崩溃问题**：修复 `set -u` 开启时默认空数组 `EXTRA_ARGS=()` 触发 `unbound variable` 报错的问题；新增安全 `.env` 逐行解析、`curl --noproxy '*'` 本机健康检查、`umask 077` 私有日志权限，以及同时监控本地 MCP 与 Cloudflare 隧道双进程退出。
- **加固 `/activity` 本机访问与防 XSS/CSRF**：
  - `is_local_only_request()` 改为严格精确匹配主机名（`127.0.0.1` / `localhost` / `[::1]`），拦截 `localhost.example.com` 类前缀绕过；
  - `/activity/rename` 强制校验 `application/json` 与同源头（`Origin` / `Sec-Fetch-Site`），防止跨站 CSRF；
  - 移除前端内联 `onclick` 字符串拼接，改用 DOM `textContent` + `addEventListener` 并补全 `"`/`'` 转义，彻底消除存储型 XSS；同时新增渲染签名比对，避免轮询每 2 秒打断选中复制。
- **修复 macOS 大小写不敏感路径绕过与 `safety.py` 边界**：`is_protected_write_path()` 在 macOS 下改为大小写不敏感匹配；`DEFAULT_WORKSPACE` 统一 `.resolve()`；补全 `/private/etc`、`/private/var` 保护，修复 `env KEY=VAL rm -rf` 与 `dd of=/dev/null` 误杀。
- **加固密钥与日志安全**：`.mcp_secret` 改为 `os.open(..., 0o600)` 原子创建；启动日志中的 32 位密钥自动脱敏，不再明文落盘到 `mcp-server.log`。
- **优化后台任务与管理员弹窗可靠性**：
  - 超过 800 字符的管理员命令直接拒绝（不再截断预览，确保所见即所执）；确认弹窗自动置顶并支持 `giving up after 115` 自动收起；超时后正确 `wait()` 回收子进程；
  - 后台任务 `asyncio.Task` 持有强引用，启动后父进程立即关闭 `log_fp`，进程退出时 `atexit` 自动清理未结束子进程与临时日志；`get_background_job` 与启动日志加载改为文件末尾 `seek` 读取，避免大日志 OOM。
- **修复 `list_skills` 统计顺序、UTF-16 `.strings` 误判与 Frontmatter 缩进解析**。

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
