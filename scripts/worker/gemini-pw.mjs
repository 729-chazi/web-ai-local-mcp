/**
 * Playwright-native Gemini Web automation actions for web-ai-local-mcp v3.0.
 *
 * Replaces ~2,995 lines of raw CDP `Runtime.evaluate` string concatenation and
 * brittle CSS polling with semantic Playwright locators (`getByRole`, `locator`),
 * native auto-wait, and `setInputFiles`.
 */

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const APP_MENTION_NAME = 'Web AI Local MCP';
export const SENTINEL = '[NEED_MCP_RESUME]';

const APPROVE_BUTTON_RE = /^(Allow|Approve|Continue|Confirm|Run|允许|同意|继续|确认|运行)$/i;
const STOP_BUTTON_RE = /(stop|cancel|停止|中止)/i;
const SEND_BUTTON_RE = /(send|submit|发送|提交)/i;
const MODEL_PICKER_RE = /(gemini|pro|flash|thinking|model|模型|思考|快速)/i;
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

/**
 * Validate attachment paths: enforce explicit canonical root whitelist (`os.tmpdir()`,
 * workspace `cwd`, `MCP_ALLOWED_ATTACHMENT_ROOTS`), reject symlinks anywhere in the
 * path chain (`realpathSync`), system/secret directories, sensitive credential filenames,
 * and files > 20 MB.
 */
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
      // Reject symlinks anywhere in parent chain
      const real = fs.realpathSync(resolved);
      // Allow macOS /var -> /private/var or /tmp -> /private/tmp canonical prefix only if leaf & non-system parents match
      const normResolved = resolved.replace(/^\/(tmp|var)\//, '/private/$1/');
      if (real !== resolved && real !== normResolved) continue;

      // Enforce explicit canonical root whitelist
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

      // Reject dot-config files directly under home dir (e.g., ~/.netrc, ~/.npmrc)
      if (path.dirname(real) === homeReal && base.startsWith('.')) continue;

      safe.push(real);
    } catch {
      // Skip invalid or inaccessible attachment paths
    }
  }
  return safe;
}

/**
 * Click any visible MCP tool-approval button on the page using accessible roles.
 * Prefers modal/dialog containers first to avoid clicking unrelated page UI buttons.
 */
export async function tryAutoApprove(page) {
  const scopes = [
    page.locator('[role="dialog"], mat-dialog-container, [aria-modal="true"]'),
    page,
  ];
  for (const scope of scopes) {
    const buttons = scope.getByRole('button', { name: APPROVE_BUTTON_RE });
    const count = await buttons.count().catch(() => 0);
    for (let i = 0; i < Math.min(count, 8); i++) {
      const btn = buttons.nth(i);
      if (await btn.isVisible().catch(() => false)) {
        const disabled = await btn.isDisabled().catch(() => true);
        if (!disabled) {
          await btn.click({ timeout: 2500 }).catch(() => {});
          return true;
        }
      }
    }
  }
  return false;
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
  // Gemini guest mode still renders a textbox alongside a top-right Sign in button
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

/**
 * Select a locked Gemini model via accessible combobox/button + menuitem/option roles.
 */
export async function ensureLockedModel(page, lockModel) {
  const target = String(lockModel || '').trim();
  if (!target || target.toLowerCase() === 'auto') {
    return { ok: true, status: 'skipped' };
  }

  const targetRe = new RegExp(target.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'i');
  const picker = page.getByRole('button', { name: MODEL_PICKER_RE }).first();
  if (!(await picker.isVisible().catch(() => false))) {
    return { ok: false, status: 'picker_not_found' };
  }
  const currentLabel = ((await picker.innerText().catch(() => '')) || (await picker.getAttribute('aria-label').catch(() => '')) || '').trim();
  if (targetRe.test(currentLabel)) {
    return { ok: true, status: 'already_selected', label: currentLabel };
  }

  await picker.click({ timeout: 3000 });
  const option = page.getByRole('menuitem', { name: targetRe })
    .or(page.getByRole('option', { name: targetRe }))
    .or(page.getByRole('button', { name: targetRe }))
    .first();

  try {
    await option.waitFor({ state: 'visible', timeout: 3000 });
    await option.click({ timeout: 3000 });
    return { ok: true, status: 'selected', target };
  } catch {
    await page.keyboard.press('Escape').catch(() => {});
    return { ok: false, status: 'option_not_found', target };
  }
}

async function submitComposerText(page, composer, text) {
  await composer.click({ timeout: 4000 });
  const tagName = await composer.evaluate((el) => el.tagName.toLowerCase()).catch(() => 'div');
  if (tagName === 'textarea' || tagName === 'input') {
    await composer.fill(text);
  } else {
    const selectAllKey = process.platform === 'darwin' ? 'Meta+A' : 'Control+A';
    await page.keyboard.press(selectAllKey).catch(() => {});
    await page.keyboard.press('Backspace').catch(() => {});
    await page.keyboard.insertText(text);
  }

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
      // Keep ownedPage=true until we confirm the page is healthy so failed navigations/logins never pin a tab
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
      return { ok: true, action: 'approved', url: page.url(), accountId, resumeAttemptId };
    }

    const snap = await inspectGeminiPage(page);
    if (snap.needsLogin) {
      return { ok: false, reason: 'needs_login', url: snap.url, accountId };
    }
    if (snap.generating) {
      await pinIfDelegate();
      return { ok: true, action: 'still_generating', url: snap.url, accountId };
    }
    if (pollMode) {
      if (snap.composerFound) await pinIfDelegate();
      return { ok: true, action: 'poll_idle', url: snap.url, accountId, composerFound: snap.composerFound };
    }

    if (lockModel) {
      await ensureLockedModel(page, lockModel).catch(() => {});
    }

    const composer = await findVisibleComposer(page);
    if (!composer) {
      return { ok: false, reason: 'composer_not_found', url: snap.url, accountId };
    }

    const promptToSend = String(delegatePrompt || `@${APP_MENTION_NAME} 继续`).trim();
    await submitComposerText(page, composer, promptToSend);
    await pinIfDelegate();
    return {
      ok: true,
      action: 'resumed',
      url: page.url(),
      convId: extractGeminiConvId(page.url()),
      accountId,
      resumeAttemptId,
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

  // Type "@" + first word so Gemini Web opens its extension mention autocomplete menu
  const words = cleanMention.split(/\s+/).filter(Boolean);
  const firstWord = words[0] || cleanMention;
  await page.keyboard.type(`@${firstWord}`, { delay: 25 });

  const targetRe = new RegExp(cleanMention.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'i');
  const mentionOption = page
    .locator('[role="listbox"] [role="option"], .mat-mdc-option, .cdk-overlay-container [role="option"]')
    .filter({ hasText: targetRe })
    .first();

  let picked = false;
  try {
    await mentionOption.waitFor({ state: 'visible', timeout: 2500 });
    await mentionOption.click({ timeout: 2500 });
    picked = true;
  } catch {
    // Fallback: complete the mention text manually if no autocomplete menu appeared
    const rest = words.slice(1).join(' ');
    if (rest) {
      await page.keyboard.insertText(` ${rest}`);
    }
  }

  if (cleanPrompt) {
    await page.keyboard.insertText(picked ? ` ${cleanPrompt}` : ` ${cleanPrompt}`);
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
  if (!checked.ok) return { ok: false, reason: checked.reason, url: checked.url, accountId };

  const { page, entry } = await pool.openIsolatedPage(accountId);
  let keepTab = false;
  try {
    await page.goto(checked.url, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    await page.waitForSelector('[role="textbox"], textarea', { timeout: 15_000 }).catch(() => {});

    const snap = await inspectGeminiPage(page);
    if (snap.needsLogin) {
      return { ok: false, reason: 'needs_login', url: snap.url, accountId };
    }

    if (lockModel) {
      await ensureLockedModel(page, lockModel).catch(() => {});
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
      return { ok: false, reason: 'composer_not_found', url: page.url(), accountId };
    }

    await insertMentionAndPrompt(page, composer, mention, promptText);

    await page.waitForURL(/\/app\/[A-Za-z0-9_-]+/, { timeout: 15_000 }).catch(() => {});
    const finalUrl = page.url();
    const convId = extractGeminiConvId(finalUrl);
    if (!convId) {
      return {
        ok: false,
        reason: 'no_conv_url',
        url: finalUrl,
        accountId,
        attachmentsCount: safeFiles.length,
      };
    }
    if (taskId) {
      await pool.setDelegateTab(String(taskId), { page, accountId, url: finalUrl });
      keepTab = true;
    }
    return {
      ok: true,
      url: finalUrl,
      convId,
      accountId,
      attachmentsCount: safeFiles.length,
    };
  } finally {
    if (!keepTab && !page.isClosed()) {
      await page.close().catch(() => {});
    }
    pool.releaseWork(entry);
  }
}

/**
 * Delete a Gemini conversation using semantic sidebar/menu buttons + native Playwright auto-wait.
 */
export async function deleteGeminiChat(pool, { url = '', accountId = 'acct-1' } = {}) {
  const checked = validateTargetUrl(url, ['gemini.google.com']);
  if (!checked.ok) return { ok: false, deleted: false, reason: checked.reason, accountId };
  const targetId = extractGeminiConvId(checked.url);
  if (!targetId) return { ok: false, deleted: false, reason: 'invalid_conv_url' };

  const { page, entry } = await pool.openIsolatedPage(accountId);
  try {
    await page.goto(checked.url, { waitUntil: 'domcontentloaded', timeout: 25_000 });
    const moreBtn = page.getByRole('button', { name: /(more|options|更多|选项)/i }).first();
    await moreBtn.waitFor({ state: 'visible', timeout: 8000 });
    await moreBtn.click({ timeout: 3000 });

    const deleteItem = page.getByRole('menuitem', { name: /(delete|删除)/i })
      .or(page.getByRole('button', { name: /(delete|删除)/i }))
      .first();
    await deleteItem.waitFor({ state: 'visible', timeout: 5000 });
    await deleteItem.click({ timeout: 3000 });

    const confirmBtn = page.getByRole('button', { name: /(delete|confirm|删除|确认)/i }).last();
    await confirmBtn.waitFor({ state: 'visible', timeout: 5000 });
    await confirmBtn.click({ timeout: 3000 });

    return { ok: true, deleted: true, convId: targetId, accountId };
  } catch (err) {
    return { ok: false, deleted: false, reason: 'delete_failed', error: String(err?.message || err), convId: targetId, accountId };
  } finally {
    await page.close().catch(() => {});
    pool.releaseWork(entry);
  }
}
