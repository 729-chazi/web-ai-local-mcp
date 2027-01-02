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
assert.deepEqual(parseModelTarget('Pro 高'), {{ full: 'Pro 高', baseModel: 'Pro', thinkingLevel: '高', levelAliases: ['高', 'high'] }});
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
      <button data-test-id="bard-mode-menu-button" type="button">Pro 高</button>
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
    const chatTarget = window.__MCP_MV3_DOM__.getEffectiveModelLockTarget('Pro 高');
    const chatBtn = getLockText();

    // Switch to Task mode
    document.getElementById('mode-chat').setAttribute('aria-selected', 'false');
    document.getElementById('mode-task').setAttribute('aria-selected', 'true');
    window.__MCP_MV3_DOM__.updateFloatingBarUI();

    const taskMode = window.__MCP_MV3_DOM__.detectGeminiPageMode();
    const taskTarget = window.__MCP_MV3_DOM__.getEffectiveModelLockTarget('Pro 高');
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
  assert.equal(modeResult.chatTarget, 'Pro 高');
  assert.equal(modeResult.taskMode, 'task');
  assert.equal(modeResult.taskTarget, 'Pro');
  assert.ok(modeResult.taskBtn.includes('·任务'), `Expected task indicator, got: ${{modeResult.taskBtn}}`);
  assert.ok(!modeResult.chatBtn.includes('·任务'), `Unexpected task indicator in chat mode: ${{modeResult.chatBtn}}`);

  // 8. Batch 1 parity checks: token-boundary matchesModelName, chip-safe insertTextAtCaret,
  //    flashLockButton target separation, loading indicator, email detection, quota hint guard
  const parityRes = await page.evaluate(() => {{
    // Token boundary
    const proMatchesPro = window.__MCP_MV3_DOM__.matchesModelName('Pro 高', 'Pro 高');
    const proDoesNotMatchPrompt = window.__MCP_MV3_DOM__.matchesModelName('Prompt Builder', 'Pro');

    // Chip-safe insertTextAtCaret (mock execCommand returning false)
    const origExec = document.execCommand;
    document.execCommand = () => false;
    const comp = document.getElementById('composer');
    comp.textContent = '';
    const chip = document.createElement('span');
    chip.setAttribute('contenteditable', 'false');
    chip.className = 'mention';
    chip.textContent = '@Web AI Local MCP';
    comp.appendChild(chip);
    window.__MCP_MV3_DOM__.insertTextAtCaret(comp, ' 继续');
    document.execCommand = origExec;
    const chipPreserved = Boolean(comp.querySelector('span.mention')) && comp.textContent.includes('继续');

    // flashLockButton targets btnLock and NOT btnApprove
    const host = document.getElementById('web-ai-local-mcp-floating-host');
    const btns = host.shadowRoot.querySelectorAll('.bar button');
    const beforeApprove = btns[2].textContent;
    window.__MCP_MV3_DOM__.flashLockButton('锁模型失败(test)', 5000);
    const lockAfter = btns[1].textContent;
    const approveAfter = btns[2].textContent;

    // Loading indicator
    const spinner = document.createElement('div');
    spinner.setAttribute('role', 'progressbar');
    spinner.style.cssText = 'width:20px;height:20px;';
    document.body.appendChild(spinner);
    const hasLoading = window.__MCP_MV3_DOM__.hasPageLoadingIndicator();
    spinner.remove();

    // Google account email detection (header only, ignores model-response)
    const header = document.createElement('header');
    const acct = document.createElement('a');
    acct.href = 'https://accounts.google.com/SignOutOptions';
    acct.setAttribute('aria-label', 'Google Account: Test User (alice@example.org)');
    header.appendChild(acct);
    document.body.appendChild(header);
    const detectedEmail = window.__MCP_MV3_DOM__.detectCurrentGoogleEmail();
    header.remove();

    // flashResumeButton targets btnResume and NOT btnApprove
    window.__MCP_MV3_DOM__.flashResumeButton('续接退避已重置', 5000);
    const resumeAfter = btns[4].textContent;
    const approveAfterResumeFlash = btns[2].textContent;

    // Time-gated two-tick sentinel stability check (immediate back-to-back must NOT jump to stable)
    const pNew = document.createElement('p');
    pNew.textContent = '\\nTurn 2\\n[NEED_MCP_RESUME]';
    document.getElementById('resp').appendChild(pNew);
    const s1 = window.__MCP_MV3_DOM__.inspectPage();
    const sImmediate = window.__MCP_MV3_DOM__.inspectPage();

    return {{
      proMatchesPro,
      proDoesNotMatchPrompt,
      chipPreserved,
      lockAfter,
      approveUnchanged: beforeApprove === approveAfter && beforeApprove === approveAfterResumeFlash,
      resumeAfter,
      hasLoading,
      detectedEmail,
      s1Stable: s1.sentinelStable,
      sImmediateStable: sImmediate.sentinelStable,
      hasForegroundVisible: typeof s1.foregroundVisible === 'boolean',
    }};
  }});
  assert.equal(parityRes.proMatchesPro, true);
  assert.equal(parityRes.proDoesNotMatchPrompt, false);
  assert.equal(parityRes.chipPreserved, true);
  assert.equal(parityRes.lockAfter, '锁模型失败(test)');
  assert.equal(parityRes.resumeAfter, '续接退避已重置');
  assert.equal(parityRes.approveUnchanged, true);
  assert.equal(parityRes.hasLoading, true);
  assert.equal(parityRes.detectedEmail, 'alice@example.org');
  assert.equal(parityRes.s1Stable, false);
  assert.equal(parityRes.sImmediateStable, false);
  assert.equal(parityRes.hasForegroundVisible, true);

  // Wait > 1000ms and re-inspect -> now time-gated 2nd tick becomes stable
  await new Promise((r) => setTimeout(r, 1050));
  const s2 = await page.evaluate(() => window.__MCP_MV3_DOM__.inspectPage());
  assert.equal(s2.sentinelStable, true);

  // 9. Regression: detached-clone spacing + unwrapPickerButton + aria-haspopup fallback + strict fail-closed send
  const lockRegression = await page.evaluate(async () => {{
    const host = document.createElement('input-area-v2');
    const wrap = document.createElement('div');
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.setAttribute('aria-haspopup', 'menu');
    btn.style.cssText = 'width:120px;height:32px;';
    const sA = document.createElement('span');
    sA.textContent = 'CustomModel';
    const sB = document.createElement('span');
    sB.textContent = '低';
    btn.appendChild(sA);
    btn.appendChild(sB);
    wrap.appendChild(btn);
    host.appendChild(wrap);
    document.body.appendChild(host);
    // Temporarily hide explicit picker to test aria-haspopup fallback
    const origPicker = document.querySelector('[data-test-id="bard-mode-menu-button"]');
    if (origPicker) origPicker.style.display = 'none';
    const lockedWrong = window.__MCP_MV3_DOM__.isCurrentModelLocked('Pro 高');
    // Fail-closed: sending on wrong model with no switchable menu option MUST block even during hydrating grace
    const eventsBefore = window.__events.length;
    const comp = document.getElementById('composer');
    comp.textContent = 'should be blocked';
    const blockedSend = await window.__MCP_MV3_DOM__.autoAttachMentionAndSend(comp, 'Web AI Local MCP');
    const eventsAfter = window.__events.length;
    sA.textContent = 'Pro';
    sB.textContent = '高';
    const lockedRight = window.__MCP_MV3_DOM__.isCurrentModelLocked('Pro 高');
    if (origPicker) origPicker.style.display = '';
    host.remove();
    return {{ lockedWrong, blockedSend, sentCountDelta: eventsAfter - eventsBefore, lockedRight }};
  }});
  assert.equal(lockRegression.lockedWrong, false);
  assert.equal(lockRegression.blockedSend, false);
  assert.equal(lockRegression.sentCountDelta, 0);
  assert.equal(lockRegression.lockedRight, true);

  // 10. Regression: sidebar stop/cancel buttons must NOT trigger isPageGenerating() or block auto-@
  const stopScopeRegression = await page.evaluate(() => {{
    const nav = document.createElement('nav');
    const b1 = document.createElement('button');
    b1.textContent = '停止测试对话';
    b1.style.cssText = 'width:100px;height:30px;';
    const b2 = document.createElement('button');
    b2.textContent = 'Cancel';
    b2.style.cssText = 'width:80px;height:30px;';
    const sideTa = document.createElement('textarea');
    sideTa.style.cssText = 'width:100px;height:30px;';
    nav.append(b1, b2, sideTa);
    document.body.appendChild(nav);

    const genWithSidebar = window.__MCP_MV3_DOM__.isPageGenerating();
    const foundComposer = window.__MCP_MV3_DOM__.findVisibleComposer();
    const composerIsMain = Boolean(foundComposer && foundComposer.id === 'composer');

    const area = document.createElement('input-area-v2');
    const realStop = document.createElement('button');
    realStop.textContent = '停止生成';
    realStop.style.cssText = 'width:80px;height:30px;';
    area.appendChild(realStop);
    document.body.appendChild(area);
    const genWithInputStop = window.__MCP_MV3_DOM__.isPageGenerating();
    area.remove();

    const sendBtnCls = document.createElement('button');
    sendBtnCls.className = 'send-button';
    const sendBtnMatched = window.__MCP_MV3_DOM__.isSendButton(sendBtnCls);

    const feedbackBtn = document.createElement('button');
    feedbackBtn.setAttribute('aria-label', 'Send feedback');
    const feedbackBlocked = window.__MCP_MV3_DOM__.isSendButton(feedbackBtn);

    const modelResp = document.createElement('model-response');
    const modelStop = document.createElement('button');
    modelStop.setAttribute('aria-label', 'Stop');
    modelStop.style.cssText = 'width:50px;height:24px;';
    modelResp.appendChild(modelStop);
    document.body.appendChild(modelResp);
    const genWithModelTurnStop = window.__MCP_MV3_DOM__.isPageGenerating();

    modelResp.remove();
    nav.remove();
    return {{ genWithSidebar, composerIsMain, genWithInputStop, sendBtnMatched, feedbackBlocked, genWithModelTurnStop }};
  }});
  assert.equal(stopScopeRegression.genWithSidebar, false);
  assert.equal(stopScopeRegression.composerIsMain, true);
  assert.equal(stopScopeRegression.genWithInputStop, true);
  assert.equal(stopScopeRegression.sendBtnMatched, true);
  assert.equal(stopScopeRegression.feedbackBlocked, false);
  assert.equal(stopScopeRegression.genWithModelTurnStop, false);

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

    def test_batch1_decide_guards_and_background_contracts(self) -> None:
        logic_path = (EXT_DIR / "logic.js").resolve().as_uri()
        node_script = f"""
import assert from 'node:assert/strict';
import {{ decideTabResume, DEFAULT_SETTINGS }} from {json.dumps(logic_path)};

const base = {{
  generating: false,
  needsLogin: false,
  composerFound: true,
  hasDraft: false,
  hasSentinel: true,
  lastTurnHash: 'h_abc',
}};

// pageReady=false blocks resume
let d = decideTabResume({{ ...base, pageReady: false, pageNotReadyReason: 'page_settling' }}, {{}}, DEFAULT_SETTINGS, 10000);
assert.equal(d.resume, false);
assert.equal(d.reason, 'page_settling');

// initialSentinelSuppressed=true blocks resume
d = decideTabResume({{ ...base, pageReady: true, initialSentinelSuppressed: true, sentinelStable: true }}, {{}}, DEFAULT_SETTINGS, 10000);
assert.equal(d.resume, false);
assert.equal(d.reason, 'initial_sentinel_suppressed');

// sentinelStable=false blocks resume until 2nd tick
d = decideTabResume({{ ...base, pageReady: true, initialSentinelSuppressed: false, sentinelStable: false }}, {{}}, DEFAULT_SETTINGS, 10000);
assert.equal(d.resume, false);
assert.equal(d.reason, 'sentinel_settling');

// All ready + stable -> resumes
d = decideTabResume({{ ...base, pageReady: true, initialSentinelSuppressed: false, sentinelStable: true }}, {{}}, DEFAULT_SETTINGS, 10000);
assert.equal(d.resume, true);
console.log('BATCH1_LOGIC_OK');
"""
        res = subprocess.run(
            ["node", "--input-type=module", "-e", node_script],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("BATCH1_LOGIC_OK", res.stdout)

        bg_src = (EXT_DIR / "background.js").read_text(encoding="utf-8")
        self.assertIn("TRIGGER_TIMEOUT_MS = 50_000", bg_src)
        self.assertIn("return 'inherit';", bg_src)
        self.assertIn("account_email", bg_src)
        self.assertIn("MCP_PAGE_SYNC", bg_src)
        self.assertIn("MCP_RESET_BACKOFF", bg_src)
        self.assertIn("MCP_FOREGROUND_TICK", bg_src)
        self.assertIn("buildBridgeStateFromReg(reg, bridgeStates[tabKey] || {})", bg_src)
        self.assertIn("lock_model: resolveBridgeLockModel(settings)", bg_src)

        content_src = (EXT_DIR / "content.js").read_text(encoding="utf-8")
        self.assertIn("preserveGeneration", content_src)
        self.assertIn("!snap.pageReady", content_src)
        self.assertIn("snap.initialSentinelSuppressed", content_src)
        self.assertIn("!snap.sentinelStable", content_src)


if __name__ == "__main__":
    unittest.main()
