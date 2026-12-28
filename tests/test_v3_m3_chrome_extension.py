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
        self.assertEqual(
            data.get("host_permissions"),
            ["https://gemini.google.com/*", "http://127.0.0.1:8765/*"],
        )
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

        # Ensure shared safety regexes stay in sync between logic.js and content.js
        logic_src = (EXT_DIR / "logic.js").read_text(encoding="utf-8")
        content_src = (EXT_DIR / "content.js").read_text(encoding="utf-8")
        for const_name in (
            "APPROVE_ALWAYS_RE",
            "APPROVE_ONCE_RE",
            "APPROVE_PLAIN_RE",
            "APPROVE_NEGATIVE_RE",
            "REJECT_SIBLING_RE",
            "BLOCKER_PROMPT_RE",
            "EXPLICIT_RESUME_PROMPT_RE",
            "UNMOUNTED_MCP_RE",
        ):
            logic_line = next((l.strip() for l in logic_src.splitlines() if f"const {const_name} =" in l), None)
            content_line = next((l.strip() for l in content_src.splitlines() if f"const {const_name} =" in l), None)
            self.assertIsNotNone(logic_line, f"Missing {const_name} in logic.js")
            self.assertEqual(logic_line, content_line, f"Regex drift for {const_name}")

    def test_bridge_allows_chrome_extension_origin_on_loopback(self):
        import server

        class _FakeClient:
            host = "127.0.0.1"

        class _FakeReq:
            client = _FakeClient()

            def __init__(self, origin: str):
                self.headers = {
                    "content-type": "application/json",
                    "origin": origin,
                    "host": "127.0.0.1:8765",
                }

        valid_id = "a" * 32
        self.assertTrue(server._is_allowed_watcher_bridge_request(_FakeReq(f"chrome-extension://{valid_id}")))
        self.assertFalse(server._is_allowed_watcher_bridge_request(_FakeReq("chrome-extension://not-valid-id")))
        self.assertFalse(server._is_allowed_watcher_bridge_request(_FakeReq("https://evil.example.com")))

    def test_logic_unit_tests_via_node(self):
        script = f"""
import assert from 'node:assert/strict';
import {{
  DEFAULT_SETTINGS,
  buildNewChatUrl,
  buildResumePrompt,
  classifyApproveLabel,
  decideTabResume,
  extractConversationId,
  hasStandaloneSentinel,
  isGeminiConversationUrl,
  isRejectSiblingLabel,
  normalizeSettings,
  parseModelTarget,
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

// 4. Bridge coordination guards (delegateManaged & headlessPhase)
assert.equal(decideTabResume({{ ...baseState, delegateManaged: true }}, {{}}, DEFAULT_SETTINGS, now).reason, 'delegate_managed');
assert.equal(decideTabResume({{ ...baseState, headlessPhase: 'running' }}, {{}}, DEFAULT_SETTINGS, now).reason, 'headless_running');

// 5. Model target parsing, tiered approval classification, sentinel & URL helpers
assert.deepEqual(parseModelTarget('Neon 高'), {{ full: 'Neon 高', baseModel: 'Neon', thinkingLevel: '高', levelAliases: ['高', 'high'] }});
assert.deepEqual(parseModelTarget('Pro'), {{ full: 'Pro', baseModel: 'Pro', thinkingLevel: '', levelAliases: [] }});
assert.equal(classifyApproveLabel('始终允许'), 1);
assert.equal(classifyApproveLabel('Allow always'), 1);
assert.equal(classifyApproveLabel('允许一次'), 2);
assert.equal(classifyApproveLabel('Allow'), 3);
assert.equal(classifyApproveLabel('Delete'), 0);
assert.equal(isRejectSiblingLabel('拒绝'), true);
assert.equal(isRejectSiblingLabel('Deny'), true);
assert.equal(isRejectSiblingLabel('Allow'), false);
assert.equal(hasStandaloneSentinel('进度如下\\n**[NEED_MCP_RESUME]**'), true);
assert.equal(hasStandaloneSentinel('当前会话未挂载本地工具，请重新挂载'), true);
assert.equal(hasStandaloneSentinel('讨论 `[NEED_MCP_RESUME]` 的实现细节'), false);
assert.equal(buildNewChatUrl('https://gemini.google.com/u/2/app/abc123'), 'https://gemini.google.com/u/2/app');
assert.equal(buildNewChatUrl('https://gemini.google.com/app/abc123'), 'https://gemini.google.com/app');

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
        <button id="dlg-deny" type="button">Deny</button>
        <button id="dlg-once" type="button">Allow once</button>
        <button id="dlg-always" type="button">Always allow</button>
      </div>
      <div data-testid="model-response" id="resp">
        <p>Discussing <code>[NEED_MCP_RESUME]</code> in docs.</p>
      </div>
      <div role="tablist" id="mode-switch">
        <button id="mode-chat" role="tab" aria-selected="true" type="button">对话</button>
        <button id="mode-task" role="tab" aria-selected="false" type="button">任务</button>
      </div>
      <div contenteditable="true" role="textbox" id="composer" style="width:300px;height:40px;border:1px solid #ccc;"></div>
      <button id="send-btn" type="button">Send</button>
      <script>
        window.__events = [];
        document.getElementById('stray-allow').addEventListener('click', () => window.__events.push('stray'));
        document.getElementById('delete-confirm').addEventListener('click', () => window.__events.push('delete-clicked'));
        document.getElementById('dlg-once').addEventListener('click', () => {{
          window.__events.push('dlg-once');
        }});
        document.getElementById('dlg-always').addEventListener('click', () => {{
          window.__events.push('dlg-always-approved');
          document.getElementById('mcp-dlg').style.display = 'none';
        }});
        document.getElementById('send-btn').addEventListener('click', () => {{
          window.__events.push('sent:' + document.getElementById('composer').textContent.trim());
        }});
      </script>
    </body></html>`);

  await page.addScriptTag({{ content: {json.dumps(content_js)} }});

  // 1. Dialog-scoped tiered approve prefers Always allow > Allow once, NEVER delete-confirmation or stray button
  const approved = await page.evaluate(() => window.__MCP_MV3_DOM__.tryClickApproveButton('Web AI Local MCP'));
  assert.equal(approved, true);
  let events = await page.evaluate(() => window.__events);
  assert.deepEqual(events, ['dlg-always-approved']);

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
  assert.deepEqual(events, ['dlg-always-approved', 'sent:@Web AI Local MCP 继续']);

  // 6. Auto-attach @Web AI Local MCP appends mention and sends
  await page.evaluate(() => {{ document.getElementById('composer').textContent = 'hello world'; }});
  const attached = await page.evaluate(() => window.__MCP_MV3_DOM__.autoAttachMentionAndSend(document.getElementById('composer'), 'Web AI Local MCP'));
  assert.equal(attached, true);
  events = await page.evaluate(() => window.__events);
  assert.equal(events[events.length - 1], 'sent:hello world @Web AI Local MCP');

  // 7. Shadow DOM floating bar renders cleanly & distinguishes Chat mode vs Task mode
  const modeResult = await page.evaluate(() => {{
    window.__MCP_MV3_DOM__.renderFloatingBar();
    const host = document.getElementById('web-ai-local-mcp-floating-host');
    const getLockText = () => host?.shadowRoot?.querySelectorAll('.bar button')?.[1]?.textContent || '';

    const chatMode = window.__MCP_MV3_DOM__.detectGeminiPageMode();
    const chatTarget = window.__MCP_MV3_DOM__.getEffectiveModelLockTarget('Neon 高');
    const chatBtn = getLockText();

    // Switch to Task mode
    document.getElementById('mode-chat').setAttribute('aria-selected', 'false');
    document.getElementById('mode-task').setAttribute('aria-selected', 'true');
    window.__MCP_MV3_DOM__.updateFloatingBarUI();

    const taskMode = window.__MCP_MV3_DOM__.detectGeminiPageMode();
    const taskTarget = window.__MCP_MV3_DOM__.getEffectiveModelLockTarget('Neon 高');
    const taskBtn = getLockText();

    return {{
      rendered: Boolean(host && host.shadowRoot && host.shadowRoot.querySelector('.bar')),
      chatMode,
      chatTarget,
      chatBtn,
      taskMode,
      taskTarget,
      taskBtn,
    }};
  }});
  assert.equal(modeResult.rendered, true);
  assert.equal(modeResult.chatMode, 'chat');
  assert.equal(modeResult.chatTarget, 'Neon 高');
  assert.equal(modeResult.taskMode, 'task');
  assert.equal(modeResult.taskTarget, 'Neon');
  assert.ok(modeResult.taskBtn.includes('·任务'), `Expected task indicator, got: ${{modeResult.taskBtn}}`);
  assert.ok(!modeResult.chatBtn.includes('·任务'), `Unexpected task indicator in chat mode: ${{modeResult.chatBtn}}`);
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
