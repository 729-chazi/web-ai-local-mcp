/**
 * Playwright-native AI Studio Web automation for web-ai-local-mcp v3.0.
 *
 * Replaces ~2,173 lines of raw CDP DOM polling with semantic Playwright locators,
 * native `setInputFiles`, and clean session management for multi-turn followups.
 */

import crypto from 'node:crypto';
import { validateSafeAttachments, validateTargetUrl } from './gemini-pw.mjs';

const AISTUDIO_URL = 'https://aistudio.google.com/prompts/new_chat';
const LOGIN_HOST_RE = /accounts\.google\.com/i;
const QUOTA_RE = /(quota|rate limit|resource exhausted|limit exceeded|too many requests|配额|请求过多|\b429\b)/i;
const PERMISSION_RE = /(permission denied|not authorized|access denied|login required|权限遭拒|没有权限)/i;
const ERROR_BANNER_SEL = '[role="alert"], .mat-mdc-snack-bar-label, .error-message, ms-error-banner, mat-snack-bar-container, [data-testid="error-banner"]';
const SESSION_IDLE_TTL_MS = Math.max(
  60_000,
  Number.parseInt(process.env.MCP_AISTUDIO_SESSION_TTL_MS || String(30 * 60_000), 10) || 30 * 60_000
);
const COMPOSER_SELS = [
  'textarea[aria-label="Enter a prompt"]',
  'ms-autosize-textarea textarea',
  'ms-prompt-input-wrapper textarea',
  'textarea[aria-label*="Type something" i]',
  'textarea[aria-label*="prompt" i]',
  'textarea[placeholder*="Type something" i]',
  'textarea[placeholder*="Start typing" i]',
  'footer textarea',
  'main textarea',
  '[contenteditable="true"][role="textbox"]',
];
const MODEL_TURN_SEL = [
  'ms-chat-turn[data-turn-role="Model"]',
  'ms-chat-turn [data-turn-role="Model"]',
  '[data-turn-role="Model"]',
  '[data-response-author="model"]',
  'ms-chat-turn.model',
  '.chat-turn-container.model',
  '.model-prompt-container',
  '[data-testid="model-response"]',
].join(', ');
const RUN_BTN_SEL = 'ms-run-button button:not(.stoppable), run-button button:not(.stoppable), button.run-button:not(.stoppable)';
const RUN_BTN_RE = /^(run|send|运行|发送)(\b|\s|$)/i;
const STOP_BTN_SEL = [
  'ms-run-button button.stoppable',
  'run-button button.stoppable',
  'button.stop-button',
  'button[aria-label*="Stop" i]',
  'button[aria-label*="Cancel" i]',
  'button[aria-label*="停止"]',
].join(', ');

export class AiStudioSessionManager {
  constructor() {
    /** @type {Map<string, { page: import('playwright-core').Page, accountId: string, createdAt: number, lastUsedAt: number }>} */
    this.sessions = new Map();
  }

  hasActiveSessionForAccount(accountId) {
    const now = Date.now();
    for (const [sid, s] of this.sessions.entries()) {
      if (s.page.isClosed() || now - s.lastUsedAt >= SESSION_IDLE_TTL_MS) {
        this.sessions.delete(sid);
        if (!s.page.isClosed()) s.page.close().catch(() => {});
        continue;
      }
      if (s.accountId === accountId) return true;
    }
    return false;
  }

  accountForSession(sessionId) {
    return this.sessions.get(String(sessionId || ''))?.accountId || '';
  }

  async closeAccountSessions(accountId) {
    const clean = String(accountId || '').trim();
    const toClose = [];
    for (const [sid, s] of this.sessions.entries()) {
      if (s.accountId === clean) {
        this.sessions.delete(sid);
        toClose.push(s);
      }
    }
    await Promise.allSettled(toClose.map((s) => s.page.close().catch(() => {})));
    return toClose.length;
  }

  async closeSession(sessionId) {
    const sid = String(sessionId || '').trim();
    const sess = this.sessions.get(sid);
    this.sessions.delete(sid);
    if (!sess) return { ok: true, closed: false, sessionId: sid };
    await sess.page.close().catch(() => {});
    return { ok: true, closed: true, sessionId: sid };
  }

  async closeAll() {
    const all = Array.from(this.sessions.values());
    this.sessions.clear();
    await Promise.allSettled(all.map((s) => s.page.close().catch(() => {})));
  }

  async _isGenerating(page) {
    return await page.evaluate((stopSel) => {
      const visible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (!style || style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      };
      for (const btn of document.querySelectorAll(stopSel)) {
        if (btn.closest('aside, ms-run-settings, [data-test-id*="settings" i], mat-dialog-container, [role="dialog"]')) continue;
        const aria = (btn.getAttribute('aria-label') || '').toLowerCase();
        if (aria.includes('sequence')) continue;
        if (visible(btn) && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true') {
          return true;
        }
      }
      for (const el of document.querySelectorAll('ms-run-button, run-button, button.run-button, [role="status"]')) {
        if (el.closest('ms-chat-turn, ms-prompt-input-wrapper, aside, ms-run-settings')) continue;
        if (!visible(el)) continue;
        const txt = (el.innerText || el.textContent || '').trim();
        if (/Running\.\.\./i.test(txt) || /^(?:progress_activity\s*)?stop$/i.test(txt) || txt === '停止') {
          return true;
        }
      }
      return false;
    }, STOP_BTN_SEL).catch(() => false);
  }

  async _readLatestModelTurn(page, preCount) {
    return await page.evaluate(({ sel, prev }) => {
      const visible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (!style || style.display === 'none' || style.visibility === 'hidden') return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      };
      // Deduplicate nested matches (e.g., ms-chat-turn containing [data-turn-role="Model"])
      const raw = Array.from(document.querySelectorAll(sel)).filter(visible);
      const turns = raw.filter((el) => !raw.some((other) => other !== el && other.contains(el)));
      if (turns.length <= prev) return { count: turns.length, text: '' };
      const latest = turns[turns.length - 1];
      const clone = latest.cloneNode(true);
      clone
        .querySelectorAll(
          'ms-thought-chunk, .thought-container, .thinking-container, [data-test-id*="thought" i], ' +
          'mat-expansion-panel, .turn-footer, ms-turn-footer, .turn-timestamp, .model-run-time-pill, ' +
          '[data-test-id*="timestamp" i], [data-test-id*="elapsed" i], .actions-container, button, ' +
          'mat-icon, .material-symbols-outlined, .material-symbols-rounded, .material-symbols-sharp, .material-icons, .google-symbols, svg'
        )
        .forEach((n) => n.remove());
      const text = (clone.innerText || clone.textContent || '')
        .replace(/\s*\d{1,2}:\d{2}\s*(?:AM|PM)\s*[·•]\s*[\d.]+\s*s\s*$/i, '')
        .trim();
      return { count: turns.length, text };
    }, { sel: MODEL_TURN_SEL, prev: preCount }).catch(() => ({ count: 0, text: '' }));
  }

  async _waitForTurnReply(page, preCount, timeoutMs) {
    const deadline = Date.now() + Math.max(5000, Number(timeoutMs || 180_000));

    let sawGenerating = false;
    let stableText = '';
    let stableHits = 0;

    while (Date.now() < deadline) {
      if (LOGIN_HOST_RE.test(page.url())) {
        return { ok: false, reason: 'needs_login', reply: '' };
      }

      // Scan only explicit alert/error banners outside chat turns so prompts mentioning "429"/"quota" never false-trigger
      const alertText = await page.evaluate((errSel) => {
        return Array.from(document.querySelectorAll(errSel))
          .filter((el) => !el.closest('ms-chat-turn, ms-prompt-input-wrapper, ms-autosize-textarea'))
          .map((el) => (el.innerText || el.textContent || '').trim())
          .filter(Boolean)
          .join('\n');
      }, ERROR_BANNER_SEL).catch(() => '');

      const snap = await this._readLatestModelTurn(page, preCount);
      if (alertText && snap.count <= preCount) {
        if (QUOTA_RE.test(alertText)) {
          return { ok: false, reason: 'quota_exceeded', error: 'AI Studio quota or rate limit hit', reply: '' };
        }
        if (PERMISSION_RE.test(alertText)) {
          return { ok: false, reason: 'permission_denied', error: 'AI Studio permission denied', reply: '' };
        }
      }

      const stopVisible = await this._isGenerating(page);
      if (stopVisible) {
        sawGenerating = true;
        stableHits = 0;
      }

      if (snap.count > preCount && !stopVisible) {
        if (snap.text) {
          const checkInlineError = (txt) => {
            if (txt.length <= 240) {
              if (QUOTA_RE.test(txt)) {
                return { ok: false, reason: 'quota_exceeded', error: txt, reply: '', turnCount: snap.count };
              }
              if (PERMISSION_RE.test(txt)) {
                return { ok: false, reason: 'permission_denied', error: txt, reply: '', turnCount: snap.count };
              }
            }
            return null;
          };
          if (sawGenerating) {
            return checkInlineError(snap.text) || { ok: true, reply: snap.text, turnCount: snap.count };
          }
          if (snap.text === stableText) {
            stableHits += 1;
            if (stableHits >= 2) {
              return checkInlineError(snap.text) || { ok: true, reply: snap.text, turnCount: snap.count };
            }
          } else {
            stableText = snap.text;
            stableHits = 1;
          }
        } else if (sawGenerating) {
          stableHits += 1;
          if (stableHits >= 4) {
            return { ok: false, reason: 'empty_reply', error: 'AI Studio finished generating with empty reply', reply: '', turnCount: snap.count };
          }
        }
      }

      await page.waitForTimeout(400);
    }

    // Timeout: return partial reply if available
    const snap = await this._readLatestModelTurn(page, preCount);
    return {
      ok: false,
      reason: 'timeout',
      error: `AI Studio response timed out after ${timeoutMs}ms`,
      reply: snap.text,
      partial: Boolean(snap.text),
    };
  }

  async _findComposer(page, timeoutMs = 15_000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      for (const sel of COMPOSER_SELS) {
        const loc = page.locator(sel);
        const n = await loc.count().catch(() => 0);
        for (let i = 0; i < n; i += 1) {
          const cand = loc.nth(i);
          const ok = await cand.isVisible().catch(() => false);
          if (!ok) continue;
          const inDialog = await cand.evaluate((el) => Boolean(el.closest('mat-dialog-container, [role="dialog"]'))).catch(() => false);
          if (!inDialog) return cand;
        }
      }
      await page.waitForTimeout(250);
    }
    const fallback = page.getByRole('textbox').first();
    await fallback.waitFor({ state: 'visible', timeout: 3000 });
    return fallback;
  }

  async _dismissOverlays(page) {
    const backdrop = page.locator('.cdk-overlay-backdrop-showing');
    for (let attempt = 0; attempt < 3; attempt += 1) {
      const hasBackdrop = await backdrop.first().isVisible().catch(() => false);
      const dialog = page.locator('mat-dialog-container, [role="dialog"]').first();
      const hasDialog = await dialog.isVisible().catch(() => false);
      if (!hasBackdrop && !hasDialog) return;
      if (hasDialog) {
        const dismissBtn = dialog.locator('button').filter({
          hasText: /^(got it|dismiss|close|continue|accept|agree|ok|not now|skip|知道了|关闭|继续|同意|跳过|以后再说)$/i,
        }).first();
        if (await dismissBtn.isVisible().catch(() => false)) {
          await dismissBtn.click({ timeout: 2000 }).catch(() => {});
        } else {
          const closeIcon = dialog.locator('button[aria-label*="close" i], button[aria-label*="dismiss" i], button[aria-label*="关闭"]').first();
          if (await closeIcon.isVisible().catch(() => false)) {
            await closeIcon.click({ timeout: 2000 }).catch(() => {});
          } else {
            await page.keyboard.press('Escape').catch(() => {});
          }
        }
      } else {
        await page.keyboard.press('Escape').catch(() => {});
      }
      await page.waitForTimeout(350);
    }
  }

  async _sendPromptOnPage(page, promptText, attachments = [], timeoutMs = 180_000) {
    const safeFiles = validateSafeAttachments(attachments);
    if (safeFiles.length > 0) {
      const fileInput = page.locator('input[type="file"]').first();
      if ((await fileInput.count().catch(() => 0)) > 0) {
        await fileInput.setInputFiles(safeFiles);
      }
    }

    const preSnap = await this._readLatestModelTurn(page, -1);
    const preCount = preSnap.count;

    const textbox = await this._findComposer(page, 15_000);
    await this._dismissOverlays(page);
    await textbox.click({ timeout: 4000 });

    const tagName = await textbox.evaluate((el) => el.tagName.toLowerCase()).catch(() => 'textarea');
    if (tagName === 'textarea' || tagName === 'input') {
      // Fast native setter avoids Playwright locator.fill() 30s timeout on 200KB+ review bundles in Angular cdkTextareaAutosize
      await textbox.evaluate((el, val) => {
        const proto = el.tagName.toLowerCase() === 'textarea'
          ? window.HTMLTextAreaElement.prototype
          : window.HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
        if (setter) {
          setter.call(el, val);
        } else {
          el.value = val;
        }
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
      }, promptText);
    } else if (promptText.length > 4000) {
      await textbox.evaluate((el, val) => {
        el.focus();
        el.textContent = val;
        el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: val }));
      }, promptText);
    } else {
      const selectAllKey = process.platform === 'darwin' ? 'Meta+A' : 'Control+A';
      await page.keyboard.press(selectAllKey).catch(() => {});
      await page.keyboard.press('Backspace').catch(() => {});
      await page.keyboard.insertText(promptText);
    }

    // Small settle so Angular enables the Run button after input event
    await page.waitForTimeout(200);

    let clicked = false;
    const primaryRun = page.locator(RUN_BTN_SEL).first();
    if (await primaryRun.isVisible().catch(() => false) && !(await primaryRun.isDisabled({ timeout: 1000 }).catch(() => true))) {
      await primaryRun.click({ timeout: 4000 });
      clicked = true;
    } else {
      const roleRun = page.getByRole('button', { name: RUN_BTN_RE }).first();
      if (await roleRun.isVisible().catch(() => false) && !(await roleRun.isDisabled({ timeout: 1000 }).catch(() => true))) {
        await roleRun.click({ timeout: 4000 });
        clicked = true;
      }
    }
    if (!clicked) {
      await page.keyboard.press(process.platform === 'darwin' ? 'Meta+Enter' : 'Control+Enter');
    }

    return await this._waitForTurnReply(page, preCount, timeoutMs);
  }

  async runWeb(pool, {
    promptText = '',
    attachments = [],
    accountId = 'acct-1',
    model = 'Pro',
    thinking = 'high',
    timeoutMs = 180_000,
    keepSession = false,
    baseUrl = AISTUDIO_URL,
  } = {}) {
    const checked = validateTargetUrl(baseUrl, ['aistudio.google.com']);
    if (!checked.ok) {
      return { ok: false, reason: checked.reason, accountId };
    }
    const { page, entry } = await pool.openIsolatedPage(accountId);
    let keptSid = '';
    try {
      await page.goto(checked.url, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      if (LOGIN_HOST_RE.test(page.url())) {
        return { ok: false, reason: 'needs_login', accountId };
      }
      if (/aistudio\.google\.com/i.test(checked.url)) {
        // Wait briefly for AI Studio's Angular shell + GenerateAccessToken OAuth init to settle
        await page.locator('ms-model-selector, button.model-selector-card').first().waitFor({ state: 'visible', timeout: 5000 }).catch(() => {});
        await page.waitForTimeout(1500);
      }

      const result = await this._sendPromptOnPage(page, String(promptText || ''), attachments, timeoutMs);
      if (keepSession && result.ok) {
        keptSid = `ais_${crypto.randomBytes(6).toString('hex')}`;
        this.sessions.set(keptSid, {
          page,
          accountId,
          createdAt: Date.now(),
          lastUsedAt: Date.now(),
        });
      }
      return {
        ...result,
        accountId,
        requestedModel: model,
        requestedThinking: thinking,
        ...(keptSid ? { session_id: keptSid } : {}),
      };
    } finally {
      if (!keptSid && !page.isClosed()) {
        await page.close().catch(() => {});
      }
      pool.releaseWork(entry);
    }
  }

  async followup(pool, { sessionId = '', promptText = '', timeoutMs = 180_000, attachments = [] } = {}) {
    const sid = String(sessionId || '').trim();
    const sess = this.sessions.get(sid);
    if (!sess || sess.page.isClosed()) {
      this.sessions.delete(sid);
      return { ok: false, reason: 'session_not_found', session_id: sid };
    }
    const entry = await pool.getContext(sess.accountId);
    entry.activeWork += 1;
    try {
      sess.lastUsedAt = Date.now();
      const result = await this._sendPromptOnPage(sess.page, String(promptText || ''), attachments, timeoutMs);
      return { ...result, accountId: sess.accountId, session_id: sid };
    } finally {
      pool.releaseWork(entry);
    }
  }
}
