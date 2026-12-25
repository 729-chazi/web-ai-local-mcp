# Claude Code Delegation Rule — Offload Verification, Review & Visual Acceptance to Gemini

Drop the section below into your project's `CLAUDE.md` (or `~/.claude/CLAUDE.md`) to let Claude Code focus on writing code while delegating heavy test execution, independent code review, and screenshot/PDF visual inspection to Gemini at **zero Claude tokens spent waiting**.

> **Prerequisite**:
> - Enable Delegate Mode in `web-ai-local-mcp` by setting `MCP_ENABLE_DELEGATE=1` in `.env` (or starting `server.py --enable-delegate`), and ensure the headless Chrome profile (`acct-1`) is signed into Google (`aistudio.google.com` & `gemini.google.com`). **No paid API key is required or supported** — `--backend auto` uses your Google AI Pro browser account's daily `aistudio.google.com` **High thinking** quota first and automatically falls back to `gemini.google.com`.

---

## Copy-Paste Block for `CLAUDE.md`

```markdown
## Post-Coding Verification & Review Delegation (Gemini AI Studio -> Gemini Web)

After finishing code edits, **do NOT** spawn Claude subagents for code review or burn context running repetitive full test suites locally. Instead, delegate verification and independent review using `delegate-to-gemini.py`:

### Backend Routing & Context Packing
- **Default (`--backend auto --thinking high`)**: Prioritizes **Google AI Studio Web UI (`aistudio.google.com`, `Pro` + `High` thinking via your Google AI Pro daily quota, zero API key needed)**, running `--test-cmd` locally and packing `git diff` + full changed files + **auto-discovered cross-file callers (`--auto-context`, ON by default, up to 12 files via local `git grep` + compact repo tree)** + native CDP `--attach` images/PDFs. If AI Studio Web hits daily quota, requires sign-in, or encounters UI/network errors, it **automatically falls back to Gemini Web CDP (`gemini.google.com`)**.
- **Cross-File Context**:
  - `--auto-context` is enabled by default (disable with `--no-auto-context`, tune count with `--max-auto-context 0..20`). It extracts modified symbols from `git diff` and automatically packs unmodified caller/reference files.
  - You can also explicitly pass up to **20** files via `--context-file <path>`.
  - Only pass `--backend gemini-web` when the task genuinely needs **interactive multi-round MCP repo exploration** or **multi-step Simulator clicks/gestures** that cannot be expressed via launch arguments.

### 1. Run Tests + Independent Code Review
```bash
python3 /path/to/web-ai-local-mcp/scripts/delegate-to-gemini.py \
  --mode verify-and-review \
  --cwd "$(pwd)" \
  --test-cmd "<YOUR_TEST_COMMAND>" \
  --prompt "Run the test command, inspect git diff + cross-file callers, and perform a strict read-only code review for bugs, regressions, security issues, and missing edge cases."
```
Add `--context-file path/to/contract.swift` (up to 20) for extra untouched files, or `--backend gemini-web` when full-repo MCP exploration is required.

### 2. Visual UI / PDF Acceptance & Zero-Token iOS Simulator Auto-Capture
For **iOS Simulator** visual acceptance, do **NOT** manually click through the Simulator or read screenshots yourself — let `delegate-to-gemini.py` launch the app directly into the target screen, capture the PNG via `xcrun simctl`, and pass it straight to Gemini in one command:

```bash
python3 /path/to/web-ai-local-mcp/scripts/delegate-to-gemini.py \
  --mode visual-acceptance \
  --cwd "$(pwd)" \
  --sim-bundle-id com.example.MyApp \
  --sim-launch-arg=-ui-screen \
  --sim-launch-arg=settings \
  --sim-wait 2.5 \
  --prompt "Verify contrast, layout alignment, truncation, and visual regressions against the spec."
```
- Use `--sim-capture` alone (without `--sim-bundle-id`) to screenshot the currently booted Simulator screen as-is.
- Add `--sim-save ./screenshots/settings.png` if you want to keep the PNG on disk (otherwise a temp file is auto-cleaned).
- Several screens in one review: repeat `--sim-shot 'list@light: -ui-screen list'` / `--sim-shot 'list-dark@dark: -ui-screen list'` (max 6, needs `--sim-device <UDID>`); add `--sim-save-dir ./screenshots` to keep them.
- For ordinary AI Studio Web delegated tasks across all modes, omit `--explore-rounds`. The reviewer can read and grep over as many useful rounds as needed, until the time budget or two consecutive no-progress rounds. Never estimate a numeric limit or change the local policy file on the user's behalf. Legacy `--explore-rounds N` is accepted but ignored, including 0. Only on explicit user direction may a separate local manual `~/.gemini-local-mcp/review-round-limit.json` setting be configured; absent/null is unrestricted by count. It is a same-account setting, not an authenticated person-only control. The result's `explore_policy` and metadata-only audit record the requested and effective limits and stop reason. A report with `review_complete=false` or `unchecked` evidence is incomplete, even if the provider emitted passed. Independent reviews can run in parallel: each one takes a free account.
- The project `AGENTS.md` / `CLAUDE.md` and the global rule files in `DELEGATE_RULE_FILES` are sent automatically, so findings cite your own rules (`--no-rules` to skip).
- The reviewer can also look at images in the repo, request extra Simulator screenshots (with `--sim-bundle-id` + `--sim-device`), read the full diff of one file and search the full test log. Check `explore_limit_hit` in the report: if set, the review was cut short.
- Already ran the tests? Pass `--test-output-file <log> --test-exit-code <code>` instead of running them again.
- For non-Simulator images/PDFs, pass up to 6 local files via `--attach ./path/to/file.png`.

### Optional nonblocking agent handles
The default command still waits for the final report. To keep working while the review runs, add `--start` to that same command. An acknowledged launch returns an opaque local `run_id`; it does not return a verdict. Keep the handle and use:
```sh
python3 /path/to/web-ai-local-mcp/scripts/delegate-to-gemini.py --poll <run_id> --wait-seconds 25
python3 /path/to/web-ai-local-mcp/scripts/delegate-to-gemini.py --resume <run_id>
```
The first command is a bounded local metadata query (0–60 seconds, no new AI work). An explicit handle opens that exact run; optionally pass `--cwd` to check its original scope. `--poll latest` matches only the current registered working-directory identity and selects the newest launch. After terminal state, the second retrieves the full result. A saved `report_id` can also be read with `--report`. To wait for several independent runs together, use `--poll-many <run_id> <run_id> --wait-seconds 25` (1–8 distinct explicit handles, one shared 0–60 second wait). It returns all sampled statuses on any terminal, unavailable, or query-error result; remaining runs continue. Remove completed handles for a later wait. Optional `--cwd` checks the frozen directory for each handle. No new AI request or cancellation is made by a batch query. Never infer review success from exit 0 of `--start` or `--poll`; check terminal `review_passed` and the full report. If acknowledgement is uncertain, query the same handle; do not launch another review just because a response was delayed. A phase records observed progress, not hidden provider activity. AI Studio Web can unwrap lossless outer JSON wrappers locally. If a confirmed later answer is malformed, a bounded same-chat format-only correction may occur without reopening the review; an uncertain verdict remains incomplete and known findings are preserved. If the report includes a private `format-evidence-…` artifact, read it locally with `--report <format-evidence-id>` only as needed; do not treat that query as a passing verdict. For Gemini Web, use a matching server and CLI version with private control-token support; old-server acknowledgements do not bind a task and must not trigger another launch. Transient local polling failures reconnect to the same accepted task within a bounded original wait; no replacement task is created. A missing task, lost authorization, identity mismatch or unconfirmed cancellation is not a successful review. Timeout or interruption stops local waiting, not the original browser task; never assume it was cancelled. Even a confirmed local cancellation does not establish that the web model has stopped.

### 3. Interpreting the Compact JSON Report & Exit Codes
The CLI blocks locally (consuming 0 Claude tokens while waiting) and prints a complete JSON report (all findings, with an explicit 256 KiB local safety boundary) (`backend`, `status`, `summary`, `tests_passed`, `blockers`, `mediums`, `minors`, `next_actions`, `artifacts`). Read the saved report offline with `--report <report_id>`. Split an oversized AI Studio Web request into explicit `--path` scopes rather than truncating; a scope-specific pass is not a whole-repository pass. Treat `review_complete=false` or `report_complete=false` as unfinished; never treat storage failure or omitted evidence as a pass:
- **Exit `0` (`status: "passed"`)**: Verification and review passed with 0 blockers. Proceed to summarize or commit.
- **Exit `1` (`status: "failed"`)**: Read `blockers[]`, `mediums[]`, `minors[]`, and `next_actions[]` from stdout, fix all reported blockers/mediums in code, and re-run `delegate-to-gemini.py` until exit `0`.
- **Exit `4` (`needs_human: true`)**: Gemini Web needs manual sign-in / CAPTCHA / 2FA. Pause and ask the user to complete login in the headless profile, then retry.
- **Exit `2` (error / timeout)**: Inspect `error`, `message`, `diagnosis`, and `context_stats` in stdout. Do **not** mistake upstream AI Studio rejections (such as `aistudio_web_permission_denied`) for local filesystem permissions — follow `diagnosis.recommended_actions` for one self-recovery attempt (e.g., split scope with `--path` if the prompt is large) before falling back to local verification or a built-in read-only subagent.
```
