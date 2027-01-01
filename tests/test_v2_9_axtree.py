"""Unit and live headless Chrome adversarial DOM tests for CDP AXTree semantic locator (Batch 4)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AXTREE_MODULE = REPO_ROOT / "scripts" / "worker" / "axtree.mjs"
CDP_CLIENT_MODULE = REPO_ROOT / "scripts" / "worker" / "cdp-client.mjs"


def _find_chrome_binary() -> str | None:
    candidates = [
        os.environ.get("CHROME_BIN", ""),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        shutil.which("google-chrome") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


class TestAxTreeSemanticLocator(unittest.TestCase):
    def test_pure_axtree_matchers_unit_and_adversarial_decoys(self):
        script = f"""
import assert from 'node:assert/strict';
import {{ findAxStopButton, findAxModelPicker }} from {json.dumps(AXTREE_MODULE.as_uri())};

const nodes = [
  {{ nodeId: '1', role: {{ value: 'RootWebArea' }}, name: {{ value: 'App' }} }},
  // Decoy navigation landmark with model-like and stop buttons
  {{ nodeId: '2', parentId: '1', role: {{ value: 'navigation' }}, name: {{ value: 'Sidebar' }} }},
  {{ nodeId: '3', parentId: '2', backendDOMNodeId: 101, role: {{ value: 'button' }}, name: {{ value: 'Pro' }}, properties: [{{ name: 'hasPopup', value: {{ value: 'menu' }} }}] }},
  {{ nodeId: '4', parentId: '2', backendDOMNodeId: 102, role: {{ value: 'button' }}, name: {{ value: 'Stop generating' }} }},
  // Decoy dialog landmark
  {{ nodeId: '5', parentId: '1', role: {{ value: 'dialog' }}, name: {{ value: 'Confirm' }} }},
  {{ nodeId: '6', parentId: '5', backendDOMNodeId: 103, role: {{ value: 'button' }}, name: {{ value: 'Stop' }} }},
  // False-positive stop phrase in main
  {{ nodeId: '7', parentId: '1', backendDOMNodeId: 104, role: {{ value: 'button' }}, name: {{ value: 'Stop sharing' }} }},
  // Disabled real stop button (must skip)
  {{ nodeId: '8', parentId: '1', backendDOMNodeId: 105, role: {{ value: 'button' }}, name: {{ value: 'Stop response' }}, properties: [{{ name: 'disabled', value: {{ value: true }} }}] }},
  // Real live stop button in Chinese
  {{ nodeId: '9', parentId: '1', backendDOMNodeId: 201, role: {{ value: 'button' }}, name: {{ value: '停止生成' }} }},
  // Forbidden action button with hasPopup (must skip)
  {{ nodeId: '10', parentId: '1', backendDOMNodeId: 202, role: {{ value: 'button' }}, name: {{ value: 'Account Pro' }}, properties: [{{ name: 'hasPopup', value: {{ value: 'menu' }} }}] }},
  // Real model picker button in main
  {{ nodeId: '11', parentId: '1', backendDOMNodeId: 203, role: {{ value: 'button' }}, name: {{ value: 'Thinking' }}, properties: [{{ name: 'hasPopup', value: {{ value: 'menu' }} }}] }},
];

const stopBtn = findAxStopButton(nodes);
assert.equal(stopBtn?.backendDOMNodeId, 201);
assert.equal(stopBtn?.name, '停止生成');

const picker = findAxModelPicker(nodes, {{ targetBaseModel: 'Pro' }});
assert.equal(picker?.backendDOMNodeId, 203);
assert.equal(picker?.name, 'Thinking');

console.log('AXTREE_UNIT_OK');
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
        self.assertIn("AXTREE_UNIT_OK", proc.stdout)

    def test_live_headless_chrome_adversarial_shadow_dom_without_css_hooks(self):
        chrome_bin = _find_chrome_binary()
        if not chrome_bin:
            self.skipTest("Chrome/Chromium binary not available for live CDP adversarial test")

        html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Adversarial Shadow DOM</title></head>
<body>
  <nav>
    <div role="button" aria-haspopup="menu" aria-label="Pro" id="decoy-nav-picker" style="width:120px;height:36px;">Pro</div>
    <div role="button" aria-label="Stop generating" id="decoy-nav-stop" style="width:120px;height:36px;">Stop</div>
  </nav>
  <div role="dialog">
    <div role="button" aria-haspopup="menu" aria-label="Thinking" id="decoy-dlg-picker" style="width:120px;height:36px;">Thinking</div>
  </div>
  <main id="host"></main>
  <script>
    const host = document.getElementById('host');
    const root = host.attachShadow({ mode: 'open' });
    root.innerHTML = `
      <style>
        .chip { display: inline-block; width: 120px; height: 36px; line-height: 36px; cursor: pointer; }
      </style>
      <div class="chip" id="real-picker" role="button" tabindex="0" aria-haspopup="menu" aria-label="Thinking">Thinking</div>
      <div class="chip" id="real-stop" role="button" tabindex="0" aria-label="Stop generating">■</div>
    `;
    window.__pickerClicked = 0;
    root.getElementById('real-picker').addEventListener('click', () => {
      window.__pickerClicked += 1;
    });
  </script>
</body>
</html>"""

        with tempfile.TemporaryDirectory(prefix="axtree-cdp-test-", ignore_cleanup_errors=True) as user_data_dir:
            proc = subprocess.Popen(
                [
                    chrome_bin,
                    "--headless=new",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-gpu",
                    "--remote-debugging-port=0",
                    f"--user-data-dir={user_data_dir}",
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                port_file = Path(user_data_dir) / "DevToolsActivePort"
                deadline = time.time() + 15.0
                port = None
                while time.time() < deadline:
                    if port_file.is_file():
                        lines = port_file.read_text(encoding="utf-8", errors="replace").splitlines()
                        if lines and lines[0].strip().isdigit():
                            port = int(lines[0].strip())
                            break
                    time.sleep(0.15)
                if port is None:
                    self.fail("Headless Chrome did not publish DevToolsActivePort in time")

                ws_url = None
                while time.time() < deadline:
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as resp:
                            targets = json.loads(resp.read().decode("utf-8"))
                        for t in targets:
                            if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                                ws_url = t["webSocketDebuggerUrl"]
                                break
                        if ws_url:
                            break
                    except Exception:
                        time.sleep(0.15)
                if not ws_url:
                    self.fail("No CDP page target found")

                node_script = f"""
import assert from 'node:assert/strict';
import {{ CdpClient }} from {json.dumps(CDP_CLIENT_MODULE.as_uri())};
import {{
  isAxStopVisible,
  openModelPickerViaAxTree,
  verifyModelPickerViaAxTree,
}} from {json.dumps(AXTREE_MODULE.as_uri())};

const cdp = new CdpClient({json.dumps(ws_url)});
await cdp.connect(5000);
try {{
  await cdp.send('Page.enable', {{}}, 5000);
  await cdp.send('DOM.enable', {{}}, 5000);
  await cdp.send('Accessibility.enable', {{}}, 5000);
  const dataUrl = 'data:text/html;charset=utf-8,' + encodeURIComponent({json.dumps(html)});
  await cdp.send('Page.navigate', {{ url: dataUrl }}, 8000);
  await new Promise((r) => setTimeout(r, 600));

  // Verify traditional CSS selectors find NOTHING (adversarial Shadow DOM + stripped hooks)
  const cssStopCount = await cdp.evalJs(`document.querySelectorAll('button[aria-label*="Stop" i], button.stop-button, .stop-icon').length`, 3000);
  const cssPickerCount = await cdp.evalJs(`document.querySelectorAll('[data-test-id="bard-mode-menu-button"], bard-mode-switcher button, button.input-area-switch').length`, 3000);
  assert.equal(cssStopCount, 0, 'CSS stop selectors must find 0 nodes');
  assert.equal(cssPickerCount, 0, 'CSS picker selectors must find 0 nodes');

  // Verify AXTree semantic locator sees the Shadow DOM stop button
  const stopVisible = await isAxStopVisible(cdp, 4000);
  assert.equal(stopVisible, true, 'AXTree must detect Shadow DOM stop button');

  // Verify AXTree skips nav/dialog decoys and opens the real Shadow DOM model picker
  const openRes = await openModelPickerViaAxTree(cdp, {{
    targetBaseModel: 'Pro',
    matchesLabelFn: (lbl) => /\\bpro\\b/i.test(lbl),
  }});
  assert.equal(openRes.status, 'opened', 'AXTree must open Shadow DOM picker: ' + JSON.stringify(openRes));
  assert.match(openRes.label, /Thinking/i);

  const clickedCount = await cdp.evalJs('window.__pickerClicked', 3000);
  assert.equal(clickedCount, 1, 'Real Shadow DOM picker click listener must fire exactly once');

  // Verify AXTree read-only verification returns the Shadow DOM picker label
  const verifyRes = await verifyModelPickerViaAxTree(cdp, {{ targetBaseModel: 'Pro' }});
  assert.ok(verifyRes && /Thinking/i.test(verifyRes.label), 'AXTree verify must read Shadow DOM picker label');

  console.log('AXTREE_LIVE_CHROME_OK');
}} finally {{
  cdp.close();
}}
"""
                res = subprocess.run(
                    ["node", "--input-type=module", "-e", node_script],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    timeout=25,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, msg=f"stderr={res.stderr}\nstdout={res.stdout}")
                self.assertIn("AXTREE_LIVE_CHROME_OK", res.stdout)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == "__main__":
    unittest.main()
