# Claude Code Delegation Rule — Offload Verification, Review & Visual Acceptance to Gemini

Drop the section below into your project's `CLAUDE.md` (or `~/.claude/CLAUDE.md`) to let Claude Code focus on writing code while delegating heavy test execution, independent code review, and screenshot/PDF visual inspection to Gemini at **zero Claude tokens spent waiting**.

> **Prerequisite**:
> - Enable Delegate Mode in `web-ai-local-mcp` by setting `MCP_ENABLE_DELEGATE=1` in `.env` (or starting `server.py --enable-delegate`), and ensure the headless Chrome profile (`acct-1`) is signed into Google (`aistudio.google.com` & `gemini.google.com`). **No paid API key is required** — `--backend auto` uses your Google AI Pro browser account's daily `aistudio.google.com` **Pro (High thinking)** quota first and automatically falls back to `gemini.google.com`.
> - (Optional) Pass `--backend ai-studio` with `GEMINI_API_KEY` / `AI_STUDIO_API_KEY_FILE` only if you explicitly want to use the paid Developer REST API.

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
- For ordinary AI Studio Web review or visual acceptance, omit `--explore-rounds`. The reviewer can read and grep over as many useful rounds as needed, until the time budget or two consecutive no-progress rounds. Never estimate a numeric limit or change the local policy file on the user's behalf. Legacy `--explore-rounds N` is accepted but ignored, including 0. Only on explicit user direction may a separate local manual `~/.gemini-local-mcp/review-round-limit.json` setting be configured; absent/null is unrestricted by count. It is a same-account setting, not an authenticated person-only control. The result's `explore_policy` and metadata-only audit record the requested and effective limits and stop reason. A report with `review_complete=false` or `unchecked` evidence is incomplete, even if the provider emitted passed. Independent reviews can run in parallel: each one takes a free account.
- The project `AGENTS.md` / `CLAUDE.md` and the global rule files in `DELEGATE_RULE_FILES` are sent automatically, so findings cite your own rules (`--no-rules` to skip).
- The reviewer can also look at images in the repo, request extra Simulator screenshots (with `--sim-bundle-id` + `--sim-device`), read the full diff of one file and search the full test log. Check `explore_limit_hit` in the report: if set, the review was cut short.
- Already ran the tests? Pass `--test-output-file <log> --test-exit-code <code>` instead of running them again.
- For non-Simulator images/PDFs, pass up to 6 local files via `--attach ./path/to/file.png`.

### 3. Interpreting the Compact JSON Report & Exit Codes
The CLI blocks locally (consuming 0 Claude tokens while waiting) and prints a compact JSON report (`<= 8 KiB`) (`backend`, `status`, `summary`, `tests_passed`, `blockers`, `mediums`, `minors`, `next_actions`, `artifacts`):
- **Exit `0` (`status: "passed"`)**: Verification and review passed with 0 blockers. Proceed to summarize or commit.
- **Exit `1` (`status: "failed"`)**: Read `blockers[]`, `mediums[]`, `minors[]`, and `next_actions[]` from stdout, fix all reported blockers/mediums in code, and re-run `delegate-to-gemini.py` until exit `0`.
- **Exit `4` (`needs_human: true`)**: Gemini Web needs manual sign-in / CAPTCHA / 2FA. Pause and ask the user to complete login in the headless profile, then retry.
- **Exit `2` (error / timeout)**: Inspect `error` and `message` in stdout; fall back to local verification only if both AI Studio and the local MCP server are unavailable.
```
