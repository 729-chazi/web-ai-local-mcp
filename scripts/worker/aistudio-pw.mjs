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
const QUOTA_RE = /(quota|rate limit|resource exhausted|limit exceeded|too many requests|\b429\b)/i;
const PERMISSION_RE = /(permission denied|not authorized|access denied|login required)/i;
const ERROR_BANNER_SEL = '[role="alert"], .error-message, mat-snack-bar-container, [data-testid="error-banner"]';
const SESSION_IDLE_TTL_MS = Math.max(
  60_000,
  Number.parseInt(process.env.MCP_AISTUDIO_SESSION_TTL_MS || String(30 * 60_000), 10) || 30 * 60_000
);
const RUN_BTN_RE = /^(run|send|运行|发送)$/i;
const STOP_BTN_RE = /(stop|cancel|停止|中止)/i;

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

  async _waitForTurnReply(page, preCount, timeoutMs) {
    const deadline = Date.now() + Math.max(5000, Number(timeoutMs || 180_000));
    const modelTurns = page.locator('[data-turn-role="Model"], ms-chat-turn[data-role="model"], .model-prompt-container, [data-testid="model-response"]');

    let sawGenerating = false;
    while (Date.now() < deadline) {
      if (LOGIN_HOST_RE.test(page.url())) {
        return { ok: false, reason: 'needs_login', reply: '' };
      }

      // Scan only explicit alert/error banners (never full document.body) so user prompts mentioning "429"/"quota" never false-trigger
      const alertText = (await page.locator(ERROR_BANNER_SEL).allInnerTexts().catch(() => [])).join('\n');
      const countNow = await modelTurns.count().catch(() => 0);
      if (alertText && countNow <= preCount) {
        if (QUOTA_RE.test(alertText)) {
          return { ok: false, reason: 'quota_exceeded', error: 'AI Studio quota or rate limit hit', reply: '' };
        }
        if (PERMISSION_RE.test(alertText)) {
          return { ok: false, reason: 'permission_denied', error: 'AI Studio permission denied', reply: '' };
        }
      }

      const stopVisible = await page.getByRole('button', { name: STOP_BTN_RE }).first().isVisible().catch(() => false);
      if (stopVisible) sawGenerating = true;

      const count = await modelTurns.count().catch(() => 0);
      if (count > preCount && !stopVisible) {
        const lastText = (await modelTurns.nth(count - 1).innerText().catch(() => '')).trim();
        if (lastText) {
          return { ok: true, reply: lastText, turnCount: count };
        }
      }

      if (sawGenerating && !stopVisible && count > preCount) {
        const lastText = (await modelTurns.nth(count - 1).innerText().catch(() => '')).trim();
        if (lastText) {
          return { ok: true, reply: lastText, turnCount: count };
        }
        return { ok: false, reason: 'empty_reply', error: 'AI Studio finished generating with empty reply', reply: '', turnCount: count };
      }

      await page.waitForTimeout(400);
    }

    // Timeout: return partial reply if available
    const count = await modelTurns.count().catch(() => 0);
    const partial = count > preCount
      ? (await modelTurns.nth(count - 1).innerText().catch(() => '')).trim()
      : '';
    return {
      ok: false,
      reason: 'timeout',
      error: `AI Studio response timed out after ${timeoutMs}ms`,
      reply: partial,
      partial: Boolean(partial),
    };
  }

  async _sendPromptOnPage(page, promptText, attachments = [], timeoutMs = 180_000) {
    const safeFiles = validateSafeAttachments(attachments);
    if (safeFiles.length > 0) {
      const fileInput = page.locator('input[type="file"]').first();
      if ((await fileInput.count().catch(() => 0)) > 0) {
        await fileInput.setInputFiles(safeFiles);
      }
    }

    const modelTurns = page.locator('[data-turn-role="Model"], ms-chat-turn[data-role="model"], .model-prompt-container, [data-testid="model-response"]');
    const preCount = await modelTurns.count().catch(() => 0);

    const textbox = page.getByRole('textbox').first();
    await textbox.waitFor({ state: 'visible', timeout: 15_000 });
    await textbox.click({ timeout: 4000 });

    const tagName = await textbox.evaluate((el) => el.tagName.toLowerCase()).catch(() => 'textarea');
    if (tagName === 'textarea' || tagName === 'input') {
      await textbox.fill(promptText);
    } else {
      const selectAllKey = process.platform === 'darwin' ? 'Meta+A' : 'Control+A';
      await page.keyboard.press(selectAllKey).catch(() => {});
      await page.keyboard.press('Backspace').catch(() => {});
      await page.keyboard.insertText(promptText);
    }

    const runBtn = page.getByRole('button', { name: RUN_BTN_RE }).first();
    if (await runBtn.isVisible().catch(() => false) && !(await runBtn.isDisabled().catch(() => true))) {
      await runBtn.click({ timeout: 4000 });
    } else {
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
