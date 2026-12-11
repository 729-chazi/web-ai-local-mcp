# Claude Code Delegation Rule — Offload Verification, Review & Visual Acceptance to Gemini Web

Drop the section below into your project's `CLAUDE.md` (or `~/.claude/CLAUDE.md`) to let Claude Code focus on writing code while delegating heavy test execution, independent code review, and screenshot/PDF visual inspection to Gemini Web via `web-ai-local-mcp` at **zero Claude tokens spent waiting**.

> **Prerequisite**: Enable Delegate Mode in `web-ai-local-mcp` by setting `MCP_ENABLE_DELEGATE=1` in `.env` (or starting `server.py --enable-delegate`), and ensure the headless Chrome profile (`acct-1`) is signed into `gemini.google.com`.

---

## Copy-Paste Block for `CLAUDE.md`

```markdown
## Post-Coding Verification & Review Delegation (Gemini Web)

After finishing code edits, **do NOT** spawn Claude subagents for code review or burn context running repetitive full test suites locally. Instead, delegate verification and independent review to Gemini Web using `delegate-to-gemini.py`:

### 1. Run Tests + Independent Code Review
```bash
python3 /path/to/web-ai-local-mcp/scripts/delegate-to-gemini.py \
  --mode verify-and-review \
  --cwd "$(pwd)" \
  --test-cmd "<YOUR_TEST_COMMAND>" \
  --prompt "Run the test command, inspect git diff, and perform a strict read-only code review for bugs, regressions, security issues, and missing edge cases."
```

### 2. Visual UI / PDF Acceptance (Native Screenshot/PDF Attachment)
When verifying UI screenshots, iOS Simulator captures, web renders, or generated PDFs, pass up to 6 local files via `--attach` (injected natively into Gemini Web's vision pipeline via Chrome CDP):

```bash
python3 /path/to/web-ai-local-mcp/scripts/delegate-to-gemini.py \
  --mode visual-acceptance \
  --cwd "$(pwd)" \
  --attach ./screenshots/home.png \
  --attach ./screenshots/detail.png \
  --prompt "Verify contrast, layout alignment, truncation, and visual regressions against the spec."
```

### 3. Interpreting the Compact JSON Report & Exit Codes
The CLI blocks locally (consuming 0 Claude tokens while waiting) and prints a `<= 3 KiB` JSON report:
- **Exit `0` (`verdict: "passed"`)**: Verification and review passed with 0 blocking issues. Proceed to summarize or commit.
- **Exit `1` (`verdict: "failed"` or `"blocked"`)**: Read `issues[]` and `next_action` from stdout, fix all reported issues in code, and re-run `delegate-to-gemini.py` until exit `0`.
- **Exit `4` (`needs_human: true`)**: Gemini Web needs manual sign-in / CAPTCHA / 2FA. Pause and ask the user to complete login in the headless profile, then retry.
- **Exit `2` (error / timeout)**: Inspect `error` and `message` in stdout; fall back to local verification only if the local MCP server is offline.
```
