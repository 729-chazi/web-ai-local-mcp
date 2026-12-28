/**
 * Playwright-native Gemini Web automation actions for web-ai-local-mcp v3.0.
 *
 * Full parity with legacy CDP worker:
 * - Tiered permission auto-approval (APPROVE_ALWAYS > APPROVE_ONCE > APPROVE_PLAIN)
 *   with Shadow DOM traversal and negative/browser-permission safety guards.
 * - 2-level model + thinking picker (`Neon 高` / `Pro 高`) + Task-mode fallback.
 * - Sidebar-based `delete_chat` with pinned-row guard and exact `/app/<id>` matching.
 * - Fast large-prompt injection (>4KB) for `contenteditable` composers.
 * - Complete RPC contract alignment (`chatUrl`, `attachedCount`, `reason`, `resume_attempt`, `chatId`).
 */

import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const APP_MENTION_NAME = 'Web AI Local MCP';
export const SENTINEL = '[NEED_MCP_RESUME]';

const STOP_BUTTON_RE = /(stop|cancel|停止|中止)/i;
const SEND_BUTTON_RE = /(send|submit|发送|提交)/i;
const MODEL_PICKER_SEL = [
  '[data-test-id="bard-mode-menu-button"]',
  'bard-mode-switcher button',
  '[data-test-id*="model-picker" i] button',
  '[data-test-id*="mode-switcher" i] button',
  'button.input-area-switch',
].join(', ');
const MODEL_PICKER_RE = /(gemini|pro|flash|neon|thinking|model|模型|思考|快速)/i;
const LOGIN_HOST_RE = /accounts\.google\.com/i;

const MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024;
const SENSITIVE_DIR_SEGMENTS = new Set([
  '.ssh',
  '.gnupg',
  '.aws',
  '.kube',
  '.gemini-local-mcp',
  '.claude',
  '.docker',
  '.gcloud',
  '.azure',
  'keychains',
]);
const SENSITIVE_EXTS = new Set(['.pem', '.key', '.p12', '.pfx', '.p8', '.jks', '.kdbx', '.ovpn', '.ppk', '.sqlite', '.sqlite3']);
const SENSITIVE_NAME_RE = /(^\.env($|\.)|secret|credential|private_key|keystore|id_rsa|id_ed25519|id_ecdsa|id_dsa|authorized_keys|known_hosts|netrc|htpasswd|api_?key|token|password|passwd|shadow|cookie|login data)/i;

export function extractGeminiConvId(url = '') {
  const m = String(url || '').match(/\/app\/([A-Za-z0-9_-]+)/);
  return m ? m[1] : '';
}

export function parseModelTarget(raw) {
  const full = String(raw || '').trim();
  if (!full || /^(auto|off|default)$/i.test(full)) {
    return { full: '', baseModel: '', thinkingLevel: '', levelAliases: [] };
  }
  const m = full.match(/^(.*?)\s+(高|中|低|high|medium|low)$/i);
  if (!m) {
    return { full, baseModel: full, thinkingLevel: '', levelAliases: [] };
  }
  const baseModel = m[1].trim();
  const lvl = m[2].toLowerCase();
  const map = {
    高: ['高', 'high'],
    high: ['高', 'high'],
    中: ['中', 'medium'],
    medium: ['中', 'medium'],
    低: ['低', 'low'],
    low: ['低', 'low'],
  };
  return {
    full,
    baseModel,
    thinkingLevel: lvl,
    levelAliases: map[lvl] || [lvl],
  };
}

/**
 * Validate navigation target URL against strict HTTPS host allowlist (preventing SSRF / file:// / chrome://).
 * Localhost HTTP URLs are ONLY permitted when `MCP_ALLOW_LOCAL_TEST_URLS=1` for automated E2E tests.
 */
export function validateTargetUrl(rawUrl, allowedHosts = ['gemini.google.com']) {
  const clean = String(rawUrl || '').trim();
  if (!clean) return { ok: false, reason: 'missing_url', url: '' };
  let parsed;
  try {
    parsed = new URL(clean);
  } catch {
    return { ok: false, reason: 'invalid_url', url: clean };
  }
  if (parsed.username !== '' || parsed.password !== '') {
    return { ok: false, reason: 'disallowed_url', url: clean };
  }
  const host = parsed.hostname.toLowerCase();
  if (parsed.protocol === 'https:' && parsed.port === '' && allowedHosts.includes(host)) {
    return { ok: true, url: parsed.toString() };
  }
  if (
    process.env.MCP_ALLOW_LOCAL_TEST_URLS === '1'
    && parsed.protocol === 'http:'
    && (host === '127.0.0.1' || host === 'localhost')
  ) {
    return { ok: true, url: parsed.toString() };
  }
  return { ok: false, reason: 'disallowed_url', url: clean };
}

function resolveAllowedAttachmentRoots(extraRoots = []) {
  const candidates = [
    os.tmpdir(),
    process.cwd(),
    ...String(process.env.MCP_ALLOWED_ATTACHMENT_ROOTS || '').split(path.delimiter),
    ...String(process.env.MCP_ALLOWED_ROOTS || '').split(path.delimiter),
    ...(Array.isArray(extraRoots) ? extraRoots : []),
  ].filter(Boolean);
  const roots = [];
  for (const raw of candidates) {
    try {
      const real = fs.realpathSync(path.resolve(String(raw).trim()));
      if (!roots.includes(real)) roots.push(real);
    } catch {
      // Ignore non-existent root
    }
  }
  return roots;
}

export function validateSafeAttachments(attachments = [], { allowedRoots = [] } = {}) {
  const safe = [];
  const homeReal = (() => {
    try { return fs.realpathSync(os.homedir()); } catch { return path.resolve(os.homedir()); }
  })();
  const roots = resolveAllowedAttachmentRoots(allowedRoots);
  const forbiddenPrefixes = ['/etc/', '/private/etc/', '/proc/', '/sys/', '/var/log/', '/private/var/log/'];

  for (const raw of Array.isArray(attachments) ? attachments : []) {
    const p = String(raw || '').trim();
    if (!p || p.includes('\0')) continue;
    try {
      const resolved = path.resolve(p);
      const st = fs.lstatSync(resolved);
      if (!st.isFile() || st.isSymbolicLink() || st.size > MAX_ATTACHMENT_BYTES) continue;
      const real = fs.realpathSync(resolved);
      const normResolved = resolved.replace(/^\/(tmp|var)\//, '/private/$1/');
      if (real !== resolved && real !== normResolved) continue;

      const withinAllowed = roots.some((root) => real === root || real.startsWith(root + path.sep));
      if (!withinAllowed) continue;

      const lowerReal = real.toLowerCase();
      if (forbiddenPrefixes.some((pref) => lowerReal.startsWith(pref))) continue;
      if (lowerReal.includes('/library/application support/google/chrome/')) continue;

      const base = path.basename(real);
      const ext = path.extname(base).toLowerCase();
      if (SENSITIVE_EXTS.has(ext) || SENSITIVE_NAME_RE.test(base)) continue;

      const parts = lowerReal.split(path.sep);
      if (parts.some((seg) => SENSITIVE_DIR_SEGMENTS.has(seg))) continue;

      if (path.dirname(real) === homeReal && base.startsWith('.')) continue;

      safe.push(real);
    } catch {
      // Skip invalid or inaccessible attachment paths
    }
  }
  return safe;
}

/**
 * Click the highest-priority visible MCP tool-approval button across Shadow DOM & dialogs:
 * Tier 1: Always allow / 始终允许
 * Tier 2: Allow once / 允许一次
 * Tier 3: Plain Allow / Approve / 允许 / 同意
 * Enforces negative-label, hard-forbidden, and browser-permission safety guards.
 */
export async function tryAutoApprove(page) {
  return await page.evaluate(() => {
    const ALWAYS_RE = /^(始终允许|总是允许|一律允许|always\s+allow(?:\s+for\s+this\s+chat|\s+always)?)$/i;
    const ONCE_RE = /^(允许一次|仅允许一次|本次允许|allow\s+once|allow\s+this\s+time)$/i;
    const PLAIN_RE = /^(允许|同意|allow|approve)$/i;
    const NEG_RE = /(deny|don't\s+allow|do\s+not\s+allow|decline|reject|cancel|block|disallow|不允许|拒绝|取消|暂不|阻止)/i;
    const HARD_FORBIDDEN_RE = /(delete\s+(?:chat|conversation|all|account)|sign\s+out|log\s+out|disconnect|remove\s+extension|删除对话|删除会话|退出登录|断开连接)/i;
    const BROWSER_PERM_RE = /(cookie|notification|clipboard|camera|microphone|geolocation|usb|midi|screen\s*share|通知|剪贴板|摄像头|麦克风|位置信息)/i;
    const STRONG_MCP_RE = /(web\s*ai\s*local\s*mcp|local\s*mcp|mcp\s*server|扩展程序|本地工具|tool\s*call)/i;

    const visible = (el) => {
      if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
      const st = window.getComputedStyle(el);
      if (!st || st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    };

    const cleanBtnText = (el) => {
      const clone = el.cloneNode(true);
      clone.querySelectorAll('mat-icon, svg, [aria-hidden="true"], .material-icons, .material-symbols-outlined, .google-symbols').forEach((n) => n.remove());
      const txt = (clone.innerText || clone.textContent || '').replace(/\s+/g, ' ').trim();
      return txt || (el.getAttribute('aria-label') || '').trim();
    };

    const collectButtons = (root, out = []) => {
      for (const el of root.querySelectorAll('button, [role="button"]')) {
        if (visible(el)) out.push(el);
      }
      for (const el of root.querySelectorAll('*')) {
        if (el.shadowRoot) collectButtons(el.shadowRoot, out);
      }
      return out;
    };

    const parentOrHost = (el) => {
      if (!el) return null;
      if (el.parentElement) return el.parentElement;
      const root = el.getRootNode && el.getRootNode();
      return root && root.host ? root.host : null;
    };

    const findContainer = (btn) => {
      let cur = btn;
      for (let i = 0; i < 10 && cur; i += 1) {
        if (cur.matches && cur.matches('[role="dialog"], mat-dialog-container, [aria-modal="true"]')) {
          return cur;
        }
        cur = parentOrHost(cur);
      }
      return btn.parentElement || document.body;
    };

    const candidates = [];
    for (const btn of collectButtons(document)) {
      const label = cleanBtnText(btn);
      if (!label || NEG_RE.test(label)) continue;
      let tier = 0;
      if (ALWAYS_RE.test(label)) tier = 1;
      else if (ONCE_RE.test(label)) tier = 2;
      else if (PLAIN_RE.test(label)) tier = 3;
      if (!tier) continue;

      const container = findContainer(btn);
      const ctxText = ((container.innerText || container.textContent || '').slice(-2400)).trim();
      if (HARD_FORBIDDEN_RE.test(ctxText)) continue;
      if (BROWSER_PERM_RE.test(ctxText) && !STRONG_MCP_RE.test(ctxText)) continue;

      const inDialog = Boolean(container.matches && container.matches('[role="dialog"], mat-dialog-container, [aria-modal="true"]'));
      candidates.push({ btn, tier, inDialog });
    }

    if (candidates.length === 0) return false;
    candidates.sort((a, b) => (a.tier - b.tier) || (Number(b.inDialog) - Number(a.inDialog)));
    const winner = candidates[0].btn;
    for (const evType of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
      winner.dispatchEvent(new MouseEvent(evType, { bubbles: true, cancelable: true, view: window }));
    }
    return true;
  }).catch(() => false);
}

/**
 * Inspect visible Gemini composer, generation state, and login status using semantic locators.
 */
export async function inspectGeminiPage(page) {
  const url = page.url();
  if (LOGIN_HOST_RE.test(url)) {
    return {
      url,
      needsLogin: true,
      generating: false,
      composerFound: false,
      composerText: '',
      convId: extractGeminiConvId(url),
    };
  }

  const stopBtn = page.getByRole('button', { name: STOP_BUTTON_RE }).first();
  const generating = await stopBtn.isVisible().catch(() => false);

  const composer = await findVisibleComposer(page);
  let composerText = '';
  if (composer) {
    composerText = (await composer.innerText().catch(() => '')).trim();
  }

  const signInControl = page
    .getByRole('link', { name: /^(sign in|登录)$/i })
    .or(page.getByRole('button', { name: /^(sign in|登录)$/i }))
    .first();
  const needsLogin = await signInControl.isVisible().catch(() => false);

  return {
    url,
    needsLogin,
    generating,
    composerFound: Boolean(composer),
    composerText,
    convId: extractGeminiConvId(url),
  };
}

export async function findVisibleComposer(page) {
  const candidates = [
    page.getByRole('textbox').first(),
    page.locator('[contenteditable="true"][role="textbox"]').first(),
    page.locator('rich-textarea [contenteditable="true"]').first(),
    page.locator('textarea').first(),
  ];
  for (const loc of candidates) {
    if (await loc.isVisible().catch(() => false)) {
      return loc;
    }
  }
  return null;
}

async function _isTaskMode(page) {
  return await page.evaluate(() => {
    const taskRe = /^(任务|task|tasks)$/i;
    for (const el of document.querySelectorAll('button.gem-segmented-button-action, button[aria-pressed], button[aria-selected], [role="tab"], [role="radio"]')) {
      const active = el.getAttribute('aria-pressed') === 'true'
        || el.getAttribute('aria-selected') === 'true'
        || el.getAttribute('aria-checked') === 'true';
      if (!active) continue;
      const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim();
      if (taskRe.test(txt)) return true;
    }
    return false;
  }).catch(() => false);
}

/**
 * Select a locked Gemini model (including 2-level thinking submenu like `Neon 高` / `Pro 高`).
 */
export async function ensureLockedModel(page, lockModel) {
  const parsed = parseModelTarget(lockModel);
  if (!parsed.full) {
    return { ok: true, status: 'skipped' };
  }

  const inTaskMode = await _isTaskMode(page);
  const effectiveFull = inTaskMode ? parsed.baseModel : parsed.full;
  const effectiveLevelAliases = inTaskMode ? [] : parsed.levelAliases;

  let picker = page.locator(MODEL_PICKER_SEL).first();
  if (!(await picker.isVisible().catch(() => false))) {
    picker = page.getByRole('button', { name: MODEL_PICKER_RE }).first();
  }
  if (!(await picker.isVisible().catch(() => false))) {
    return { ok: false, status: 'picker_not_found', target: effectiveFull };
  }

  const readPickerLabel = async () => (
    ((await picker.innerText().catch(() => '')) || (await picker.getAttribute('aria-label').catch(() => '')) || '')
      .replace(/\s+/g, ' ')
      .trim()
  );

  const fullRe = new RegExp(effectiveFull.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'i');
  const baseRe = new RegExp(parsed.baseModel.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'i');

  const currentLabel = await readPickerLabel();
  if (fullRe.test(currentLabel)) {
    return { ok: true, status: 'already_selected', label: currentLabel, target: effectiveFull };
  }

  await picker.click({ timeout: 3000 });
  await page.waitForTimeout(300);

  // Try direct full-target match first
  const directOpt = page.getByRole('menuitem', { name: fullRe })
    .or(page.getByRole('option', { name: fullRe }))
    .or(page.locator('.cdk-overlay-container [role="menuitem"], .cdk-overlay-container [role="option"], .cdk-overlay-container button').filter({ hasText: fullRe }))
    .first();

  if (await directOpt.isVisible().catch(() => false)) {
    await directOpt.click({ timeout: 3000 });
    return { ok: true, status: 'selected', target: effectiveFull, label: await readPickerLabel() };
  }

  // Step 1: Select baseModel
  const baseOpt = page.getByRole('menuitem', { name: baseRe })
    .or(page.getByRole('option', { name: baseRe }))
    .or(page.locator('.cdk-overlay-container [role="menuitem"], .cdk-overlay-container [role="option"], .cdk-overlay-container button').filter({ hasText: baseRe }))
    .first();

  if (!(await baseOpt.isVisible().catch(() => false))) {
    await page.keyboard.press('Escape').catch(() => {});
    return { ok: false, status: 'option_not_found', target: effectiveFull };
  }
  await baseOpt.click({ timeout: 3000 });
  await page.waitForTimeout(360);

  if (effectiveLevelAliases.length === 0) {
    return { ok: true, status: 'selected', target: effectiveFull, label: await readPickerLabel() };
  }

  // Step 2: Reopen picker if menu closed and pick 2-level thinking submenu
  const menuOpen = await page.locator('.cdk-overlay-container [role="menuitem"], gem-menu-item').first().isVisible().catch(() => false);
  if (!menuOpen) {
    await picker.click({ timeout: 3000 }).catch(() => {});
    await page.waitForTimeout(300);
  }

  const thinkTrigger = page.locator('gem-menu-item[value="thinking_level"]')
    .or(page.locator('gem-menu gem-menu-item[aria-haspopup="true"], .cdk-overlay-container [role="menuitem"][aria-haspopup="true"]').filter({ hasText: /(思考等级|thinking\s*level)/i }))
    .first();

  if (!(await thinkTrigger.isVisible().catch(() => false))) {
    // Task-mode / single-level fallback: accept baseModel if picker already reflects baseModel
    await page.keyboard.press('Escape').catch(() => {});
    const afterLabel = await readPickerLabel();
    if (baseRe.test(afterLabel)) {
      return { ok: true, status: 'selected_base_fallback', target: parsed.baseModel, label: afterLabel };
    }
    return { ok: false, status: 'thinking_submenu_not_found', target: effectiveFull };
  }

  await thinkTrigger.hover({ timeout: 2000 }).catch(() => {});
  await thinkTrigger.click({ timeout: 2500 }).catch(() => {});
  await page.waitForTimeout(250);

  const lvlRe = new RegExp(`(?:^|\\b|\\s)(?:${effectiveLevelAliases.map((a) => a.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})(?:$|\\b|\\s)`, 'i');
  const lvlOpt = page.locator('.cdk-overlay-container [role="menuitem"], .cdk-overlay-container [role="option"], gem-menu-item').filter({ hasText: lvlRe }).first();
  if (await lvlOpt.isVisible().catch(() => false)) {
    await lvlOpt.click({ timeout: 2500 });
    await page.waitForTimeout(250);
    return { ok: true, status: 'selected', target: effectiveFull, label: await readPickerLabel() };
  }

  await page.keyboard.press('Escape').catch(() => {});
  return { ok: false, status: 'thinking_level_not_found', target: effectiveFull };
}

async function _fastInsertText(page, composer, text, { replace = true } = {}) {
  const clean = String(text || '');
  const tagName = await composer.evaluate((el) => el.tagName.toLowerCase()).catch(() => 'div');
  if (tagName === 'textarea' || tagName === 'input') {
    await composer.evaluate((el, { val, rep }) => {
      const proto = el.tagName.toLowerCase() === 'textarea'
        ? window.HTMLTextAreaElement.prototype
        : window.HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
      const next = rep ? val : `${el.value || ''}${val}`;
      if (setter) setter.call(el, next);
      else el.value = next;
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
    }, { val: clean, rep: replace });
    return;
  }

  if (replace) {
    const selectAllKey = process.platform === 'darwin' ? 'Meta+A' : 'Control+A';
    await page.keyboard.press(selectAllKey).catch(() => {});
    await page.keyboard.press('Backspace').catch(() => {});
  }

  if (clean.length > 4000) {
    await composer.evaluate((el, { val, rep }) => {
      el.focus();
      if (rep) {
        el.textContent = val;
      } else {
        el.appendChild(document.createTextNode(val));
      }
      el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: val }));
    }, { val: clean, rep: replace });
  } else if (clean) {
    await page.keyboard.insertText(clean);
  }
}

async function submitComposerText(page, composer, text) {
  await composer.click({ timeout: 4000 });
  await _fastInsertText(page, composer, text, { replace: true });

  const sendBtn = page.getByRole('button', { name: SEND_BUTTON_RE }).first();
  if (await sendBtn.isVisible().catch(() => false) && !(await sendBtn.isDisabled().catch(() => true))) {
    await sendBtn.click({ timeout: 4000 });
    return;
  }
  await composer.press('Enter');
}

/**
 * Perform headless auto-resume on a Gemini conversation URL.
 */
export async function performResume(pool, {
  url,
  accountId = 'acct-1',
  pollMode = false,
  lockModel = undefined,
  delegateTaskId = '',
  delegatePrompt = '',
  resumeAttemptId = '',
} = {}) {
  const checked = validateTargetUrl(url, ['gemini.google.com']);
  if (!checked.ok) return { ok: false, reason: checked.reason, url: checked.url, accountId };
  const cleanUrl = checked.url;

  const tabKey = String(delegateTaskId || '').trim();
  const existingTab = tabKey ? pool.delegateTabs.get(tabKey) : null;
  const canReuseTab = Boolean(existingTab && existingTab.accountId === accountId && !existingTab.page.isClosed());
  let page = canReuseTab ? existingTab.page : null;
  let entry = null;
  let ownedPage = false;

  try {
    if (!page) {
      const opened = await pool.openIsolatedPage(accountId);
      page = opened.page;
      entry = opened.entry;
      ownedPage = true;
      await page.goto(cleanUrl, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    } else {
      entry = await pool.getContext(accountId);
      entry.activeWork += 1;
    }

    const pinIfDelegate = async () => {
      if (tabKey && ownedPage) {
        await pool.setDelegateTab(tabKey, { page, accountId, url: page.url() });
        ownedPage = false;
      }
    };

    await page.waitForSelector('[role="textbox"], textarea, button', { timeout: 10_000 }).catch(() => {});

    const approved = await tryAutoApprove(page);
    if (approved) {
      await pinIfDelegate();
      return {
        ok: true,
        reason: 'approved_permission',
        action: 'approved',
        url: page.url(),
        accountId,
        resumeAttemptId,
      };
    }

    const snap = await inspectGeminiPage(page);
    if (snap.needsLogin) {
      return { ok: false, reason: 'auth_required', needs_human: true, url: snap.url, accountId };
    }
    if (snap.generating) {
      await pinIfDelegate();
      return { ok: true, reason: 'still_generating', action: 'still_generating', url: snap.url, accountId };
    }
    if (pollMode) {
      if (snap.composerFound) await pinIfDelegate();
      return { ok: true, reason: 'idle', action: 'poll_idle', url: snap.url, accountId, composerFound: snap.composerFound };
    }

    if (lockModel) {
      const ml = await ensureLockedModel(page, lockModel).catch(() => ({ ok: false, status: 'error' }));
      if (!ml.ok && ml.status !== 'skipped') {
        return {
          ok: false,
          reason: 'model_lock_blocked',
          status: ml.status === 'picker_not_found' ? 'no_picker' : ml.status,
          submission_state: 'not_sent',
          modelLock: ml,
          url: snap.url,
          accountId,
        };
      }
    }

    const composer = await findVisibleComposer(page);
    if (!composer) {
      return { ok: false, reason: 'no_composer', url: snap.url, accountId };
    }

    const isDelegateNudge = Boolean(delegatePrompt);
    const promptToSend = String(delegatePrompt || `@${APP_MENTION_NAME} 继续`).trim();
    const mentionPrefix = `@${APP_MENTION_NAME}`;
    if (promptToSend.toLowerCase().startsWith(mentionPrefix.toLowerCase())) {
      const rest = promptToSend.slice(mentionPrefix.length).trim() || '继续';
      await insertMentionAndPrompt(page, composer, APP_MENTION_NAME, rest);
    } else {
      await submitComposerText(page, composer, promptToSend);
    }
    await pinIfDelegate();
    const attemptKind = isDelegateNudge ? 'nudge' : 'sentinel';
    const userTurnCount = await page.evaluate(() => {
      const nodes = document.querySelectorAll('user-query, [data-turn-role="user"], [data-testid="user-query"], .user-query-text');
      return nodes.length;
    }).catch(() => 0);
    const fingerprintHash = crypto
      .createHash('sha256')
      .update(`${attemptKind}:${promptToSend.replace(/\s+/g, ' ').trim()}`)
      .digest('hex');
    return {
      ok: true,
      reason: isDelegateNudge ? 'delegate_nudged' : 'resumed',
      action: 'resumed',
      url: page.url(),
      convId: extractGeminiConvId(page.url()),
      accountId,
      resumeAttemptId,
      ...(resumeAttemptId
        ? {
          resume_attempt: {
            id: resumeAttemptId,
            kind: attemptKind,
            user_turns: Math.max(1, Number(userTurnCount) || 1),
            fingerprint_hash: fingerprintHash,
            created_at: Math.floor(Date.now() / 1000),
          },
        }
        : {}),
    };
  } finally {
    if (ownedPage && page && !page.isClosed()) {
      await page.close().catch(() => {});
    }
    pool.releaseWork(entry);
  }
}

async function insertMentionAndPrompt(page, composer, mention, promptText) {
  const cleanMention = String(mention || '').trim();
  const cleanPrompt = String(promptText || '').trim();
  if (!cleanMention) {
    await submitComposerText(page, composer, cleanPrompt);
    return;
  }

  await composer.click({ timeout: 4000 });
  const tagName = await composer.evaluate((el) => el.tagName.toLowerCase()).catch(() => 'div');
  if (tagName === 'textarea' || tagName === 'input') {
    await submitComposerText(page, composer, `@${cleanMention} ${cleanPrompt}`.trim());
    return;
  }

  const selectAllKey = process.platform === 'darwin' ? 'Meta+A' : 'Control+A';
  await page.keyboard.press(selectAllKey).catch(() => {});
  await page.keyboard.press('Backspace').catch(() => {});

  const words = cleanMention.split(/\s+/).filter(Boolean);
  const firstWord = words[0] || cleanMention;
  await page.keyboard.type(`@${firstWord}`, { delay: 25 });

  const targetRe = new RegExp(cleanMention.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'i');
  const mentionOption = page
    .locator('[role="listbox"] [role="option"], .mat-mdc-option, .cdk-overlay-container [role="option"]')
    .filter({ hasText: targetRe })
    .first();

  try {
    await mentionOption.waitFor({ state: 'visible', timeout: 2500 });
    await mentionOption.click({ timeout: 2500 });
  } catch {
    const rest = words.slice(1).join(' ');
    if (rest) {
      await page.keyboard.insertText(` ${rest}`);
    }
  }

  if (cleanPrompt) {
    await _fastInsertText(page, composer, ` ${cleanPrompt}`, { replace: false });
  }

  const sendBtn = page.getByRole('button', { name: SEND_BUTTON_RE }).first();
  if (await sendBtn.isVisible().catch(() => false) && !(await sendBtn.isDisabled().catch(() => true))) {
    await sendBtn.click({ timeout: 4000 });
    return;
  }
  await composer.press('Enter');
}

/**
 * Dispatch a new delegated task in an isolated Gemini tab with optional attachments.
 */
export async function dispatchDelegateTask(pool, {
  taskId = '',
  promptText = '',
  mention = APP_MENTION_NAME,
  attachments = [],
  accountId = 'acct-1',
  lockModel = undefined,
  baseUrl = 'https://gemini.google.com/app',
} = {}) {
  const checked = validateTargetUrl(baseUrl, ['gemini.google.com']);
  if (!checked.ok) return { ok: false, reason: checked.reason, url: checked.url, chatUrl: checked.url, submission_state: 'not_sent', accountId };

  const { page, entry } = await pool.openIsolatedPage(accountId);
  let keepTab = false;
  try {
    await page.goto(checked.url, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await page.waitForSelector('[role="textbox"], textarea', { timeout: 15_000 }).catch(() => {});

    const snap = await inspectGeminiPage(page);
    if (snap.needsLogin) {
      return { ok: false, reason: 'auth_required', needs_human: true, submission_state: 'not_sent', url: snap.url, chatUrl: snap.url, accountId };
    }

    let modelLock = { ok: true, status: 'skipped' };
    if (lockModel) {
      modelLock = await ensureLockedModel(page, lockModel).catch(() => ({ ok: false, status: 'error' }));
      if (!modelLock.ok && modelLock.status !== 'skipped') {
        return {
          ok: false,
          reason: 'model_lock_blocked',
          status: modelLock.status === 'picker_not_found' ? 'no_picker' : modelLock.status,
          submission_state: 'not_sent',
          modelLock,
          url: page.url(),
          chatUrl: page.url(),
          accountId,
        };
      }
    }

    const safeFiles = validateSafeAttachments(attachments);
    if (safeFiles.length > 0) {
      const fileInput = page.locator('input[type="file"]').first();
      if ((await fileInput.count().catch(() => 0)) > 0) {
        await fileInput.setInputFiles(safeFiles);
      }
    }

    const composer = await findVisibleComposer(page);
    if (!composer) {
      return { ok: false, reason: 'no_composer', submission_state: 'not_sent', url: page.url(), chatUrl: page.url(), accountId };
    }

    await insertMentionAndPrompt(page, composer, mention, promptText);

    await page.waitForURL(/\/app\/[A-Za-z0-9_-]+/, { timeout: 15_000 }).catch(() => {});
    const finalUrl = page.url();
    const convId = extractGeminiConvId(finalUrl);
    if (!convId) {
      return {
        ok: false,
        reason: 'no_concrete_chat_url',
        submission_state: 'ambiguous',
        url: finalUrl,
        chatUrl: finalUrl,
        accountId,
        attachedCount: safeFiles.length,
        attachmentsCount: safeFiles.length,
        modelLock,
      };
    }
    if (taskId) {
      await pool.setDelegateTab(String(taskId), { page, accountId, url: finalUrl });
      keepTab = true;
    }
    return {
      ok: true,
      url: finalUrl,
      chatUrl: finalUrl,
      convId,
      accountId,
      attachedCount: safeFiles.length,
      attachmentsCount: safeFiles.length,
      liveDelegateTab: keepTab,
      modelLock,
    };
  } finally {
    if (!keepTab && !page.isClosed()) {
      await page.close().catch(() => {});
    }
    pool.releaseWork(entry);
  }
}

/**
 * Delete a Gemini conversation via sidebar navigation (exact `/app/<id>` match, pinned-row guard).
 */
export async function deleteGeminiChat(pool, { url = '', accountId = 'acct-1' } = {}) {
  const checked = validateTargetUrl(url, ['gemini.google.com']);
  if (!checked.ok) return { ok: false, deleted: false, reason: checked.reason, accountId };
  const targetId = extractGeminiConvId(checked.url);
  if (!targetId) return { ok: false, deleted: false, reason: 'invalid_conv_url' };

  const { page, entry } = await pool.openIsolatedPage(accountId);
  try {
    const parsedUrl = new URL(checked.url);
    const isRealGemini = parsedUrl.hostname === 'gemini.google.com';
    const navTarget = isRealGemini ? 'https://gemini.google.com/app' : checked.url;
    await page.goto(navTarget, { waitUntil: 'domcontentloaded', timeout: 25_000 });

    if (isRealGemini) {
      if (LOGIN_HOST_RE.test(page.url())) {
        return { ok: false, deleted: false, reason: 'auth_required', needs_human: true, chatId: targetId, convId: targetId, accountId };
      }
      // Expand sidebar if collapsed
      const sideToggle = page.locator(
        'button[data-test-id="side-nav-sparkle-button"], button[data-test-id="side-nav-menu-button"], button[aria-label*="主菜单"], button[aria-label*="主選單"], button[aria-label*="Main menu" i]'
      ).first();
      const hasLinks = await page.locator('a[href*="/app/"]').count().catch(() => 0);
      if (hasLinks === 0 && (await sideToggle.isVisible().catch(() => false))) {
        await sideToggle.click({ timeout: 2500 }).catch(() => {});
        await page.waitForTimeout(600);
      }

      // Locate exact target conversation in sidebar (<360px, outside main) with up to 3 scroll steps
      const found = await page.evaluate(async (tid) => {
        const pathRe = new RegExp(`^(?:/u/\\d+)?/app/${tid.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}$`);
        const findLink = () => {
          for (const a of document.querySelectorAll('a[href*="/app/"]')) {
            if (a.closest('main')) continue;
            const r = a.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0 || r.left >= 360) continue;
            try {
              const p = new URL(a.href, location.origin).pathname;
              if (pathRe.test(p)) return a;
            } catch {}
          }
          return null;
        };
        const scroller = document.querySelector(
          'bard-sidenav infinite-scroller, bard-sidenav .overflow-container, side-navigation-v2 infinite-scroller, side-navigation-v2 .overflow-container, [data-test-id="overflow-container"]'
        );
        let link = findLink();
        for (let step = 0; !link && scroller && step < 3; step += 1) {
          scroller.scrollTop += 600;
          await new Promise((r) => setTimeout(r, 350));
          link = findLink();
        }
        if (!link) return { found: false };
        const row = link.closest('[data-test-id="conversation"], gem-nav-list-item, li, div') || link.parentElement;
        const rowText = (row?.innerText || '') + ' ' + (row?.getAttribute('aria-label') || '');
        const pinned = Boolean(
          row?.querySelector('[data-test-id*="pin"], [aria-label*="Pinned" i], [aria-label*="已固定"], [aria-label*="已置顶"]')
          || /\b(push_pin|keep)\b/i.test(rowText)
        );
        if (pinned) return { found: true, pinned: true };
        row?.scrollIntoView({ block: 'center' });
        row?.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true }));
        const optBtn = row?.querySelector('button[aria-label*="more" i], button[aria-label*="option" i], button[aria-label*="更多"], button[aria-label*="选项"], button[data-test-id*="actions-menu"]');
        if (optBtn) {
          optBtn.click();
          return { found: true, pinned: false, clickedMenu: true };
        }
        return { found: true, pinned: false, clickedMenu: false };
      }, targetId);

      if (!found.found) {
        return { ok: false, deleted: false, reason: 'not_found', chatId: targetId, convId: targetId, accountId };
      }
      if (found.pinned) {
        return { ok: false, deleted: false, reason: 'pinned_protected', chatId: targetId, convId: targetId, accountId };
      }
      if (!found.clickedMenu) {
        return { ok: false, deleted: false, reason: 'menu_not_found', chatId: targetId, convId: targetId, accountId };
      }
    } else {
      const moreBtn = page.getByRole('button', { name: /(more|options|更多|选项)/i }).first();
      await moreBtn.waitFor({ state: 'visible', timeout: 8000 });
      await moreBtn.click({ timeout: 3000 });
    }

    const deleteItem = page.getByRole('menuitem', { name: /(delete|删除)/i })
      .or(page.getByRole('button', { name: /(delete|删除)/i }))
      .first();
    await deleteItem.waitFor({ state: 'visible', timeout: 5000 });
    await deleteItem.click({ timeout: 3000 });

    const confirmBtn = page.getByRole('button', { name: /(delete|confirm|删除|确认)/i }).last();
    await confirmBtn.waitFor({ state: 'visible', timeout: 5000 });
    await confirmBtn.click({ timeout: 3000 });

    return { ok: true, deleted: true, chatId: targetId, convId: targetId, accountId };
  } catch (err) {
    return { ok: false, deleted: false, reason: 'delete_failed', error: String(err?.message || err), chatId: targetId, convId: targetId, accountId };
  } finally {
    await page.close().catch(() => {});
    pool.releaseWork(entry);
  }
}
