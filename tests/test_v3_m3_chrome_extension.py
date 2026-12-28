import json
import os
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EXT_DIR = REPO_ROOT / "chrome-extension"


class TestV3M3ChromeExtension(unittest.TestCase):
    def test_manifest_v3_security_and_structure(self):
        manifest_path = EXT_DIR / "manifest.json"
        self.assertTrue(manifest_path.is_file())
        data = json.loads(manifest_path.read_text(encoding="utf-8"))

        self.assertEqual(data.get("manifest_version"), 3)
        self.assertEqual(
            sorted(data.get("permissions", [])),
            ["alarms", "scripting", "storage", "tabs"],
        )
        self.assertEqual(data.get("host_permissions"), ["https://gemini.google.com/*"])
        self.assertEqual(data.get("background", {}).get("service_worker"), "background.js")
        self.assertEqual(data.get("background", {}).get("type"), "module")
        self.assertEqual(data.get("action", {}).get("default_popup"), "popup.html")

        for rel in ("background.js", "content.js", "logic.js", "popup.html", "popup.js", "README.md"):
            self.assertTrue((EXT_DIR / rel).is_file(), f"Missing {rel}")

        # Ensure zero eval / innerHTML usage across extension scripts
        for js_name in ("background.js", "content.js", "logic.js", "popup.js"):
            src = (EXT_DIR / js_name).read_text(encoding="utf-8")
            self.assertNotIn("innerHTML", src, f"innerHTML forbidden in {js_name}")
            self.assertNotIn("eval(", src, f"eval() forbidden in {js_name}")

    def test_logic_unit_tests_via_node(self):
        script = f"""
import assert from 'node:assert/strict';
import {{
  DEFAULT_SETTINGS,
  buildResumePrompt,
  decideTabResume,
  extractConversationId,
  isGeminiConversationUrl,
  normalizeSettings,
}} from {(EXT_DIR / 'logic.js').as_uri()!r};

// 1. Strict URL validation
assert.equal(isGeminiConversationUrl('https://gemini.google.com/app/abc12345'), true);
assert.equal(isGeminiConversationUrl('https://gemini.google.com/u/2/app/xyz_9876'), true);
assert.equal(isGeminiConversationUrl('https://gemini.google.com/app'), false);
assert.equal(isGeminiConversationUrl('http://gemini.google.com/app/abc12345'), false);
assert.equal(isGeminiConversationUrl('https://gemini.google.com:8443/app/abc12345'), false);
assert.equal(isGeminiConversationUrl('https://user:pass@gemini.google.com/app/abc12345'), false);
assert.equal(isGeminiConversationUrl('https://evil.example.com/app/abc12345'), false);
assert.equal(extractConversationId('https://gemini.google.com/u/1/app/conv_42'), 'conv_42');

// 2. Prompt builder & bounds (including explicit 0 clamping to min)
assert.equal(buildResumePrompt(DEFAULT_SETTINGS), '@Web AI Local MCP 继续');
assert.equal(normalizeSettings({{ cooldownSec: 0 }}).cooldownSec, 10);
assert.equal(normalizeSettings({{ cooldownSec: 1 }}).cooldownSec, 10);
assert.equal(normalizeSettings({{ cooldownSec: 9999 }}).cooldownSec, 300);
assert.equal(normalizeSettings({{ maxConsecutiveAttempts: 0 }}).maxConsecutiveAttempts, 1);
assert.equal(normalizeSettings({{ pollIntervalMin: 0 }}).pollIntervalMin, 0.5);

// 3. Resume decision guards
const baseState = {{
  needsLogin: false,
  generating: false,
  composerFound: true,
  hasDraft: false,
  hasSentinel: true,
  lastTurnHash: 'turn_hash_1',
}};
const now = 1_700_000_000_000;

assert.equal(decideTabResume({{ ...baseState, hasDraft: true }}, {{}}, DEFAULT_SETTINGS, now).reason, 'user_draft_present');
assert.equal(decideTabResume({{ ...baseState, hasSentinel: false }}, {{}}, DEFAULT_SETTINGS, now).reason, 'no_sentinel');
assert.equal(decideTabResume({{ ...baseState, generating: true }}, {{}}, DEFAULT_SETTINGS, now).reason, 'generating');
assert.equal(decideTabResume(baseState, {{}}, {{ ...DEFAULT_SETTINGS, enabled: false }}, now).reason, 'disabled');

const r1 = decideTabResume(baseState, {{}}, DEFAULT_SETTINGS, now);
assert.equal(r1.resume, true);
assert.equal(r1.nextRecord.attemptsOnTurn, 1);

// Cooldown blocks immediate re-fire
const r2 = decideTabResume(baseState, r1.nextRecord, DEFAULT_SETTINGS, now + 5_000);
assert.equal(r2.resume, false);
assert.equal(r2.reason, 'cooldown');

// Max consecutive attempts on same turn
const maxRec = {{ lastActionAt: now - 60_000, lastResumedTurnHash: 'turn_hash_1', attemptsOnTurn: 5 }};
assert.equal(decideTabResume(baseState, maxRec, DEFAULT_SETTINGS, now).reason, 'max_attempts_reached');

// New turn hash resets attempts counter
const rNewTurn = decideTabResume({{ ...baseState, lastTurnHash: 'turn_hash_2' }}, maxRec, DEFAULT_SETTINGS, now);
assert.equal(rNewTurn.resume, true);
assert.equal(rNewTurn.nextRecord.attemptsOnTurn, 1);

console.log('LOGIC_OK');
"""
        res = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("LOGIC_OK", res.stdout)

    def test_content_script_real_chrome_e2e(self):
        if not (REPO_ROOT / "node_modules" / "playwright-core").is_dir():
            self.skipTest("playwright-core not installed")

        content_js = (EXT_DIR / "content.js").read_text(encoding="utf-8")
        runner = f"""
import assert from 'node:assert/strict';
import {{ chromium }} from 'playwright-core';
import {{ findChromeBinary }} from {(REPO_ROOT / 'scripts' / 'worker' / 'browser-pool.mjs').as_uri()!r};

const bin = findChromeBinary();
if (!bin) {{
  console.log('NO_CHROME');
  process.exit(0);
}}

const browser = await chromium.launch({{ executablePath: bin, headless: true }});
try {{
  const page = await browser.newPage();
  await page.setContent(`<!doctype html>
    <html><body>
      <button id="stray-allow" type="button">Allow</button>
      <div role="dialog" id="delete-dlg">
        <p>Delete conversation permanently?</p>
        <button id="delete-confirm" type="button">Confirm</button>
      </div>
      <div role="dialog" id="mcp-dlg">
        <p>Allow Web AI Local MCP to run tool?</p>
        <button id="dlg-allow" type="button">Allow</button>
      </div>
      <div data-testid="model-response" id="resp">
        <p>Discussing <code>[NEED_MCP_RESUME]</code> in docs.</p>
      </div>
      <div contenteditable="true" role="textbox" id="composer" style="width:300px;height:40px;border:1px solid #ccc;"></div>
      <button id="send-btn" type="button">Send</button>
      <script>
        window.__events = [];
        document.getElementById('stray-allow').addEventListener('click', () => window.__events.push('stray'));
        document.getElementById('delete-confirm').addEventListener('click', () => window.__events.push('delete-clicked'));
        document.getElementById('dlg-allow').addEventListener('click', () => {{
          window.__events.push('dlg-approved');
          document.getElementById('mcp-dlg').style.display = 'none';
        }});
        document.getElementById('send-btn').addEventListener('click', () => {{
          window.__events.push('sent:' + document.getElementById('composer').textContent.trim());
        }});
      </script>
    </body></html>`);

  await page.addScriptTag({{ content: {json.dumps(content_js)} }});

  // 1. Dialog-scoped approve clicks verified MCP dialog, NEVER delete-confirmation or stray button
  const approved = await page.evaluate(() => window.__MCP_MV3_DOM__.tryClickApproveButton('Web AI Local MCP'));
  assert.equal(approved, true);
  let events = await page.evaluate(() => window.__events);
  assert.deepEqual(events, ['dlg-approved']);

  // 2. Sentinel inside <code> must NOT trigger hasSentinel
  let snap = await page.evaluate(() => window.__MCP_MV3_DOM__.inspectPage());
  assert.equal(snap.hasSentinel, false);

  // 3. Standalone trailing [NEED_MCP_RESUME] line triggers hasSentinel
  await page.evaluate(() => {{
    const p = document.createElement('p');
    p.textContent = '\\n[NEED_MCP_RESUME]';
    document.getElementById('resp').appendChild(p);
  }});

  // 4. Draft protection: typing text sets hasDraft=true
  await page.evaluate(() => {{ document.getElementById('composer').textContent = 'user draft'; }});
  snap = await page.evaluate(() => window.__MCP_MV3_DOM__.inspectPage());
  assert.equal(snap.hasDraft, true);
  assert.equal(snap.hasSentinel, true);
  assert.equal(snap.composerFound, true);

  // 5. Clearing draft allows submitResumePrompt to inject & click Send
  await page.evaluate(() => {{ document.getElementById('composer').textContent = ''; }});
  snap = await page.evaluate(() => window.__MCP_MV3_DOM__.inspectPage());
  assert.equal(snap.hasDraft, false);

  const sent = await page.evaluate(() => window.__MCP_MV3_DOM__.submitResumePrompt('@Web AI Local MCP 继续'));
  assert.equal(sent, true);
  events = await page.evaluate(() => window.__events);
  assert.deepEqual(events, ['dlg-approved', 'sent:@Web AI Local MCP 继续']);

  // 6. Auto-attach @Web AI Local MCP appends mention and sends
  await page.evaluate(() => {{ document.getElementById('composer').textContent = 'hello world'; }});
  const attached = await page.evaluate(() => window.__MCP_MV3_DOM__.autoAttachMentionAndSend(document.getElementById('composer'), 'Web AI Local MCP'));
  assert.equal(attached, true);
  events = await page.evaluate(() => window.__events);
  assert.equal(events[events.length - 1], 'sent:hello world @Web AI Local MCP');
  console.log('E2E_OK');
}} finally {{
  await browser.close();
}}
"""
        res = subprocess.run(
            ["node", "--input-type=module", "-e", runner],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("E2E_OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
