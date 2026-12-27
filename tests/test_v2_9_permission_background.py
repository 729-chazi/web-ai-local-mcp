"""Unit tests for background/occluded Chrome MCP permission dialog auto-approval."""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
USERSCRIPT = ROOT / "scripts" / "gemini-mcp-auto-resume.user.js"
WORKER = ROOT / "scripts" / "headless-resume-worker.mjs"


class BackgroundPermissionApprovalTests(unittest.TestCase):
    def test_headless_launch_args_include_anti_throttling_flags(self) -> None:
        src = WORKER.read_text(encoding="utf-8")
        for flag in (
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
        ):
            self.assertIn(flag, src)

    def test_headless_not_ready_checks_permission_dialog_before_bailing(self) -> None:
        src = WORKER.read_text(encoding="utf-8")
        self.assertIn("approvedBeforeReady = await tryAutoApproveInHeadless(guarded(cdp))", src)
        self.assertIn("if (document.hidden && inDialog) return true;", src)
        self.assertIn("__mcpHeadlessApprovedAt", src)

    def test_userscript_approves_opacity_zero_dialog_when_hidden_but_rejects_display_none_and_forbidden(self) -> None:
        src = USERSCRIPT.read_text(encoding="utf-8")
        start = src.index("function isPermissionButtonVisible(")
        end = src.index("function collectVisibleButtons(")
        fn_src = src[start:end]

        node_script = f"""
        const assert = require('assert');
        let hidden = true;
        let focused = false;
        const document = {{
          get hidden() {{ return hidden; }},
          hasFocus: () => focused,
        }};
        const isVisible = () => false;
        let styles = new Map();
        const getComputedStyle = (el) => styles.get(el) || {{ display: 'block', visibility: 'visible', opacity: '1' }};

        {fn_src}

        const mkBtn = (style, {{ inDialog = true, rect = {{ width: 0, height: 0 }}, parentElement = null, attrs = {{}} }} = {{}}) => {{
          const el = {{
            nodeType: 1,
            isConnected: true,
            parentElement,
            hasAttribute: (k) => Object.prototype.hasOwnProperty.call(attrs, k),
            getAttribute: (k) => (Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null),
            closest: (sel) => (inDialog ? {{ sel }} : null),
            getBoundingClientRect: () => rect,
          }};
          styles.set(el, style);
          return el;
        }};

        // 1. Background tab + opacity: 0 + 0x0 rect inside dialog -> MUST be visible for permission click
        const bgDialogBtn = mkBtn({{ display: 'inline-flex', visibility: 'visible', opacity: '0' }});
        assert.strictEqual(isPermissionButtonVisible(bgDialogBtn), true);

        // 2. Unfocused foreground window + opacity: 0 dialog with real rect -> MUST be visible
        hidden = false;
        focused = false;
        const unfocusedBtn = mkBtn({{ display: 'inline-flex', visibility: 'visible', opacity: '0' }}, {{ rect: {{ width: 80, height: 32 }} }});
        assert.strictEqual(isPermissionButtonVisible(unfocusedBtn), true);

        // 3. display: none or visibility: hidden -> MUST remain rejected even when hidden
        hidden = true;
        assert.strictEqual(isPermissionButtonVisible(mkBtn({{ display: 'none', visibility: 'visible', opacity: '1' }})), false);
        assert.strictEqual(isPermissionButtonVisible(mkBtn({{ display: 'block', visibility: 'hidden', opacity: '1' }})), false);

        // 3b. Ancestor display: none or hidden attr in background tab -> MUST remain rejected (P1 audit fix)
        const hiddenParent = mkBtn({{ display: 'none', visibility: 'visible', opacity: '1' }});
        const childOfHidden = mkBtn({{ display: 'inline-flex', visibility: 'visible', opacity: '1' }}, {{ parentElement: hiddenParent }});
        assert.strictEqual(isPermissionButtonVisible(childOfHidden), false);

        // 3c. Background tab + 0x0 non-dialog button -> MUST remain rejected
        const bgNonDialog0x0 = mkBtn({{ display: 'inline-flex', visibility: 'visible', opacity: '1' }}, {{ inDialog: false, rect: {{ width: 0, height: 0 }} }});
        assert.strictEqual(isPermissionButtonVisible(bgNonDialog0x0), false);

        // 4. Focused foreground non-dialog opacity: 0 -> MUST remain rejected
        hidden = false;
        focused = true;
        const nonDialogOpacity0 = mkBtn({{ display: 'block', visibility: 'visible', opacity: '0' }}, {{ inDialog: false, rect: {{ width: 80, height: 32 }} }});
        assert.strictEqual(isPermissionButtonVisible(nonDialogOpacity0), false);
        console.log('OK');
        """
        proc = subprocess.run(
            ["node", "-e", node_script],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr} stdout={proc.stdout}")
        self.assertIn("OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
