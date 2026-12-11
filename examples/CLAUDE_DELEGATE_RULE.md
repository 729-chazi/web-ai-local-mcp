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

### Backend Routing & Important Limitations
- **Default (`--backend auto --thinking high`)**: Prioritizes **Google AI Studio Web UI (`aistudio.google.com`, `Pro` + `High` thinking via your Google AI Pro daily quota, zero API key needed)**, running `--test-cmd` locally and packing `git diff` + full changed files + native CDP `--attach` images/PDFs. If AI Studio Web hits daily quota, requires sign-in, or encounters UI/network errors, it **automatically falls back to Gemini Web CDP (`gemini.google.com`)**.
- **AI Studio Web Limitation (No MCP Tools)**: On `aistudio.google.com`, Gemini **cannot** browse unmodified repository files or run extra commands on its own—it only sees `--test-cmd` output, `git diff`, changed files, `--attach`, and `--context-file`.
  - If your change depends on unmodified interfaces/types/configs, pass `--context-file <path>` (up to 8 files).
  - If the task requires **cross-repo exploration** (e.g. small diff with wide indirect callers, multi-file debugging across untouched modules), explicitly pass `--backend gemini-web` so Gemini Web can inspect the full repo via local MCP tools.

### 1. Run Tests + Independent Code Review
```bash
python3 /path/to/web-ai-local-mcp/scripts/delegate-to-gemini.py \
  --mode verify-and-review \
  --cwd "$(pwd)" \
  --test-cmd "<YOUR_TEST_COMMAND>" \
  --prompt "Run the test command, inspect git diff, and perform a strict read-only code review for bugs, regressions, security issues, and missing edge cases."
```
Add `--context-file path/to/contract.py` when unmodified files are needed for review, or `--backend gemini-web` when full-repo MCP exploration is required.

### 2. Visual UI / PDF Acceptance (Native Screenshot/PDF Attachment)
When verifying UI screenshots, iOS Simulator captures, web renders, or generated PDFs, pass up to 6 local files via `--attach` (sent as inline multimodal parts to AI Studio, or injected natively into Gemini Web via Chrome CDP on fallback):

```bash
python3 /path/to/web-ai-local-mcp/scripts/delegate-to-gemini.py \
  --mode visual-acceptance \
  --cwd "$(pwd)" \
  --attach ./screenshots/home.png \
  --attach ./screenshots/detail.png \
  --prompt "Verify contrast, layout alignment, truncation, and visual regressions against the spec."
```

### 3. Interpreting the Compact JSON Report & Exit Codes
The CLI blocks locally (consuming 0 Claude tokens while waiting) and prints a `<= 3 KiB` JSON report (`backend`, `status`, `summary`, `tests_passed`, `blockers`, `mediums`, `minors`, `next_actions`, `artifacts`):
- **Exit `0` (`status: "passed"`)**: Verification and review passed with 0 blockers. Proceed to summarize or commit.
- **Exit `1` (`status: "failed"`)**: Read `blockers[]`, `mediums[]`, `minors[]`, and `next_actions[]` from stdout, fix all reported blockers/mediums in code, and re-run `delegate-to-gemini.py` until exit `0`.
- **Exit `4` (`needs_human: true`)**: Gemini Web needs manual sign-in / CAPTCHA / 2FA. Pause and ask the user to complete login in the headless profile, then retry.
- **Exit `2` (error / timeout)**: Inspect `error` and `message` in stdout; fall back to local verification only if both AI Studio and the local MCP server are unavailable.
```
