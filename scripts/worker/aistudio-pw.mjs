/**
 * Playwright-native AI Studio Web automation for web-ai-local-mcp v3.0.
 *
 * Full parity with legacy CDP worker: real model & thinking selection,
 * post-run silent-downgrade verification, Tools toggles (Grounding / Code
 * Execution / URL Context), partial-reply salvage on timeout/transient errors,
 * and complete RPC response contract alignment with `headless_resume.py`.
 */

import crypto from 'node:crypto';
import { validateSafeAttachments, validateTargetUrl } from './gemini-pw.mjs';

const AISTUDIO_URL = 'https://aistudio.google.com/prompts/new_chat';
const LOGIN_HOST_RE = /accounts\.google\.com/i;
const AISTUDIO_ERROR_ROUTE_RE = /^https:\/\/aistudio\.google\.com\/(?:4\d{2}|5\d{2})(?:[/?#]|$)/i;
const MEDIA_TERMS_RE = /(terms of service|media terms|additional terms|generative ai|服务条款|使用条款|条款和条件)/i;
const API_MONITOR_URL_RE = /(GenerateAccessToken|GenerateContent|StreamGenerateContent|alkalimakersuite|generativelanguage)/i;
const QUOTA_RE = /(quota|rate limit|resource exhausted|limit exceeded|too many requests|超出配额|额度已用完|今日额度|请求过于频繁|每日限额|配额|请求过多|\b429\b)/i;
const PERMISSION_RE = /(permission denied|not authorized|access denied|login required|权限遭拒|没有权限)/i;
const INTERNAL_ERROR_RE = /^(?:an internal error has occurred|internal server error|发生内部错误|内部错误)(?:[.!。！]|$)/i;
const SERVICE_UNAVAILABLE_RE = /^(?:service(?:\s+is)?\s+unavailable|the service is temporarily unavailable|temporarily unavailable|backend error|connection\s+interrupted|model\s+(?:(?:isn['’]t|is\s+not)\s+available|is\s+(?:currently\s+)?unavailable)(?:\s+right\s+now)?|服务暂不可用|模型当前不可用)(?:[.!。！,，:：]|$)/i;
const GEN_FAILED_RE = /^(?:failed to generate content|生成内容失败|request contains an invalid argument)(?:[.!。！,，:：]|$)/i;
const ERROR_BANNER_SEL = '[role="alert"], .mat-mdc-snack-bar-label, .error-message, ms-error-banner, mat-snack-bar-container, [data-testid="error-banner"]';
const MODEL_PICKER_SEL = [
  'ms-model-selector button',
  'ms-model-selector-v3 button',
  '[data-test-id*="model-selector" i] button',
  'button.model-selector-card',
  'aside button[aria-haspopup]',
].join(', ');
const MODEL_OPTION_SEL = [
  '.cdk-overlay-container [role="option"]',
  '.cdk-overlay-container [role="menuitem"]',
  'ms-model-carousel-row button.content-button',
  'ms-model-carousel-row .model-title',
  '.cdk-overlay-container button',
  'mat-dialog-container button',
].join(', ');
const THINKING_SELECT_SEL = [
  'ms-thinking-level mat-select',
  '[data-test-id*="thinking" i] mat-select',
  'mat-select[aria-label*="Thinking" i]',
  'mat-select[aria-label*="思考"]',
].join(', ');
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

function _envBool(name, fallback) {
  const raw = process.env[name];
  if (raw === undefined || raw === null || String(raw).trim() === '') return fallback;
  return !['0', 'false', 'no', 'off'].includes(String(raw).trim().toLowerCase());
}

function _buildModelTokens(model) {
  const raw = String(model || '').trim();
  if (!raw) return [];
  const low = raw.toLowerCase();
  const normalized = low.replace(/[-_]+/g, ' ').replace(/\s+/g, ' ').trim();
  const tokens = [low];
  if (normalized && !tokens.includes(normalized)) tokens.push(normalized);
  const m = normalized.match(/^gemini\s+[\d.]+\s+(.+)$/);
  if (m && m[1]) {
    const suffix = m[1].trim();
    const generic = new Set(['gemini', 'pro', 'flash', 'ultra', 'preview', 'exp', 'latest', 'thinking', 'fast']);
    if (suffix && !generic.has(suffix) && !tokens.includes(suffix)) {
      tokens.push(suffix);
    }
  }
  return tokens;
}

function _labelMatchesModel(label, model) {
  const cleanLabel = String(label || '').toLowerCase().replace(/[-_]+/g, ' ').replace(/\s+/g, ' ').trim();
  if (!cleanLabel) return false;
  const tokens = _buildModelTokens(model);
  if (tokens.length === 0) return true;
  return tokens.some((tok) => {
    const esc = tok.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    return new RegExp(`(?:^|[^a-z0-9])${esc}(?:$|[^a-z0-9])`, 'i').test(cleanLabel);
  });
}

function _thinkingAliases(thinking) {
  const t = String(thinking || 'high').trim().toLowerCase();
  if (t === 'off' || t === 'none' || t === 'default') return [];
  if (t === 'low' || t === '低') return ['low', '低'];
  if (t === 'medium' || t === 'med' || t === '中') return ['medium', '中'];
  if (t === 'xhigh' || t === 'max' || t === '极高') return ['xhigh', 'max', '极高'];
  return ['high', '高'];
}

export class AiStudioSessionManager {
  constructor() {
    /** @type {Map<string, { page: import('playwright-core').Page, accountId: string, model: string, createdAt: number, lastUsedAt: number }>} */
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

  async _readModelLabel(page) {
    return await page.evaluate((sel) => {
      const visible = (el) => {
        if (!el) return false;
        const st = window.getComputedStyle(el);
        if (!st || st.display === 'none' || st.visibility === 'hidden') return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      };
      for (const el of document.querySelectorAll(sel)) {
        if (!visible(el)) continue;
        const clone = el.cloneNode(true);
        clone.querySelectorAll('mat-icon, svg, .material-symbols-outlined, .material-icons, .material-symbols-rounded, .google-symbols').forEach((n) => n.remove());
        clone.querySelectorAll('br').forEach((br) => br.replaceWith(' '));
        clone.querySelectorAll('div, p, span, li, section, header, h1, h2, h3, h4, h5, h6').forEach((b) => {
          b.append(' ');
        });
        const txt = (clone.textContent || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
        if (txt) return txt;
      }
      return '';
    }, MODEL_PICKER_SEL).catch(() => '');
  }

  async _findVisibleModelPicker(page) {
    const loc = page.locator(MODEL_PICKER_SEL);
    const count = await loc.count().catch(() => 0);
    for (let i = 0; i < count; i += 1) {
      const cand = loc.nth(i);
      const vis = await cand.isVisible().catch(() => false);
      if (!vis) continue;
      const disabled = await cand.isDisabled().catch(() => true);
      if (!disabled) return cand;
    }
    return null;
  }

  async _selectModel(page, model, { failClosedIfMissing = false } = {}) {
    const target = String(model || '').trim();
    if (!target || target.toLowerCase() === 'auto' || target.toLowerCase() === 'default') {
      return { ok: true, skipped: true, observed: await this._readModelLabel(page) };
    }
    if (LOGIN_HOST_RE.test(page.url())) {
      return { ok: false, reason: 'auth_required', observed: '' };
    }
    const picker = await this._findVisibleModelPicker(page);
    if (!picker) {
      if (LOGIN_HOST_RE.test(page.url())) {
        return { ok: false, reason: 'auth_required', observed: '' };
      }
      if (failClosedIfMissing) {
        return { ok: false, reason: 'model_not_set', observed: '' };
      }
      return { ok: true, skipped: true, observed: '' };
    }
    const before = await this._readModelLabel(page);
    if (_labelMatchesModel(before, target)) {
      return { ok: true, alreadySelected: true, observed: before };
    }

    try {
      await picker.click({ timeout: 3500 });
    } catch {
      await picker.evaluate((el) => {
        if (!el.disabled && el.getAttribute('aria-disabled') !== 'true') el.click();
      }).catch(() => {});
    }

    const tokens = _buildModelTokens(target);
    let clicked = false;
    const pickDeadline = Date.now() + 2500;
    while (Date.now() < pickDeadline) {
      await page.waitForTimeout(150);
      clicked = await page.evaluate(({ optSel, toks }) => {
        const forbidden = /(?:upgrade|subscribe|billing|api\s*key|升级|订阅)/i;
        const visible = (el) => {
          const st = window.getComputedStyle(el);
          if (!st || st.display === 'none' || st.visibility === 'hidden') return false;
          const r = el.getBoundingClientRect();
          return r.width > 0 && r.height > 0;
        };
        const items = Array.from(document.querySelectorAll(optSel)).filter(visible);
        for (const item of items) {
          const txt = (item.innerText || item.textContent || '').replace(/\s+/g, ' ').trim();
          if (!txt || forbidden.test(txt)) continue;
          const low = txt.toLowerCase().replace(/[-_]+/g, ' ');
          if (toks.some((t) => {
            const esc = t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
            return new RegExp(`(?:^|[^a-z0-9])${esc}(?:$|[^a-z0-9])`, 'i').test(low);
          })) {
            item.click();
            return true;
          }
        }
        return false;
      }, { optSel: MODEL_OPTION_SEL, toks: tokens }).catch(() => false);
      if (clicked) break;
    }

    if (!clicked) {
      await page.keyboard.press('Escape').catch(() => {});
      if (LOGIN_HOST_RE.test(page.url())) {
        return { ok: false, reason: 'auth_required', observed: before };
      }
      return { ok: false, reason: 'model_not_set', observed: before };
    }

    for (let i = 0; i < 10; i += 1) {
      await page.waitForTimeout(250);
      const after = await this._readModelLabel(page);
      if (_labelMatchesModel(after, target)) {
        return { ok: true, observed: after };
      }
    }
    const finalLabel = await this._readModelLabel(page);
    await page.keyboard.press('Escape').catch(() => {});
    return { ok: false, reason: 'model_not_set', observed: finalLabel };
  }

  async _selectThinking(page, thinking, { failClosedIfMissing = false } = {}) {
    const aliases = _thinkingAliases(thinking);
    if (aliases.length === 0) return { ok: true, skipped: true };
    const trigger = page.locator(THINKING_SELECT_SEL).first();
    if (!(await trigger.isVisible().catch(() => false))) {
      if (failClosedIfMissing) {
        return { ok: false, reason: 'thinking_not_set', observed: '' };
      }
      return { ok: true, skipped: true };
    }
    const readVal = async () => (
      (await trigger.innerText().catch(() => '')) || ''
    ).replace(/\s+/g, ' ').trim().toLowerCase();

    const matchesAlias = (txt) => aliases.some((a) => txt.includes(a.toLowerCase()));
    const before = await readVal();
    if (matchesAlias(before)) return { ok: true, alreadySelected: true, observed: before };

    await trigger.click({ timeout: 3000 }).catch(() => {});
    await page.waitForTimeout(250);

    const picked = await page.evaluate((als) => {
      const opts = Array.from(document.querySelectorAll('.cdk-overlay-container [role="option"], mat-option'));
      for (const opt of opts) {
        const st = window.getComputedStyle(opt);
        if (!st || st.display === 'none' || st.visibility === 'hidden') continue;
        const txt = (opt.innerText || opt.textContent || '').replace(/\s+/g, ' ').trim().toLowerCase();
        if (als.some((a) => txt.includes(a.toLowerCase()))) {
          opt.click();
          return true;
        }
      }
      return false;
    }, aliases).catch(() => false);

    if (!picked) {
      await page.keyboard.press('Escape').catch(() => {});
      return { ok: false, reason: 'thinking_not_set', observed: before };
    }
    await page.waitForTimeout(250);
    const after = await readVal();
    if (matchesAlias(after)) return { ok: true, observed: after };
    await page.keyboard.press('Escape').catch(() => {});
    return { ok: false, reason: 'thinking_not_set', observed: after };
  }

  async _applyToolToggles(page) {
    const desired = {
      grounding: _envBool('MCP_AISTUDIO_GROUNDING', true),
      code_execution: _envBool('MCP_AISTUDIO_CODE_EXECUTION', true),
      url_context: _envBool('MCP_AISTUDIO_URL_CONTEXT', false),
    };
    const res = await page.evaluate(async (want) => {
      const visible = (el) => {
        if (!el) return false;
        const st = window.getComputedStyle(el);
        if (!st || st.display === 'none' || st.visibility === 'hidden') return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      };
      // Expand collapsed Tools accordion if present
      for (const el of document.querySelectorAll('[aria-expanded="false"]')) {
        if (!visible(el)) continue;
        const label = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
        if (/^(?:tools|工具)(?:\s|\d|\(|$)/i.test(label)) {
          el.click();
        }
      }
      const patterns = {
        grounding: /grounding with google search|google\s*搜索/i,
        code_execution: /code execution|代码执行/i,
        url_context: /url context|url\s*上下文|网址上下文/i,
      };
      const readSwitchLabel = (sw) => {
        const aria = (sw.getAttribute('aria-label') || '').trim();
        if (aria) return aria;
        const labelledBy = (sw.getAttribute('aria-labelledby') || '').trim();
        if (labelledBy) {
          const joined = labelledBy
            .split(/\s+/)
            .map((id) => document.getElementById(id)?.textContent || '')
            .join(' ')
            .trim();
          if (joined) return joined;
        }
        let cur = sw.parentElement;
        for (let depth = 0; depth < 6 && cur; depth += 1) {
          if (cur.querySelectorAll('[role="switch"]').length === 1) {
            const t = (cur.innerText || cur.textContent || '').replace(/\s+/g, ' ').trim();
            if (t) return t;
          }
          cur = cur.parentElement;
        }
        return '';
      };

      const switches = Array.from(document.querySelectorAll('[role="switch"]')).filter(visible);
      const states = {};
      for (const sw of switches) {
        const lbl = readSwitchLabel(sw);
        for (const [key, re] of Object.entries(patterns)) {
          if (!re.test(lbl)) continue;
          const targetOn = Boolean(want[key]);
          const isOn = sw.getAttribute('aria-checked') === 'true';
          if (isOn !== targetOn) {
            sw.click();
            const deadline = Date.now() + 300;
            while (Date.now() < deadline && (sw.getAttribute('aria-checked') === 'true') !== targetOn) {
              await new Promise((r) => setTimeout(r, 20));
            }
          }
          states[key] = sw.getAttribute('aria-checked') === 'true';
        }
      }
      return states;
    }, desired).catch(() => ({}));

    if (desired.grounding === false && res.grounding === true) {
      return { ok: false, reason: 'tools_not_set', states: res };
    }
    return { ok: true, states: res };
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
      clone.querySelectorAll('br').forEach((br) => br.replaceWith('\n'));
      clone.querySelectorAll('p, div, li, tr, h1, h2, h3, h4, h5, h6, pre, blockquote').forEach((b) => {
        b.append('\n');
      });
      const text = (clone.textContent || '')
        .replace(/\n{3,}/g, '\n\n')
        .replace(/\s*\d{1,2}:\d{2}\s*(?:AM|PM)\s*[·•]\s*[\d.]+\s*s\s*$/i, '')
        .trim();
      return { count: turns.length, text };
    }, { sel: MODEL_TURN_SEL, prev: preCount }).catch(() => ({ count: 0, text: '' }));
  }

  _checkErrorRoute(url, accountId = '') {
    const raw = String(url || '');
    if (!AISTUDIO_ERROR_ROUTE_RE.test(raw)) return null;
    const m = raw.match(/\/(\d{3})(?:[/?#]|$)/);
    const code = m ? m[1] : 'error';
    const httpStatus = Number.parseInt(code, 10) || undefined;
    const isAuthErr = httpStatus === 401 || httpStatus === 403;
    return {
      ok: false,
      reason: isAuthErr ? 'permission_denied' : 'generation_service_unavailable',
      error: `AI Studio redirected to error page /${code} (${raw})`,
      submission_state: 'not_sent',
      failure_stage: isAuthErr ? 'authentication' : 'navigation',
      http_status: httpStatus,
      url: raw,
      accountId,
      account_id: accountId,
    };
  }

  _classifyErrorText(txt, { partialText = '', startedAt = Date.now(), turnCount = 0 } = {}) {
    const clean = String(txt || '').trim();
    const elapsed = Math.max(0, Date.now() - startedAt);
    const hasPartial = Boolean(partialText);
    const partialFields = hasPartial
      ? { partial_reply: partialText, partial_reply_chars: partialText.length, can_resume_session: true }
      : { partial_reply: '', partial_reply_chars: 0, can_resume_session: false };

    if (QUOTA_RE.test(clean)) {
      return {
        ok: false,
        reason: 'quota_exceeded',
        error: `AI Studio 网页端配额受限：${clean.slice(0, 200)}`,
        reply: partialText,
        text: partialText,
        submission_state: hasPartial ? 'confirmed' : 'rejected',
        failure_stage: 'generation',
        failure_observed_after_ms: elapsed,
        turnCount,
        ...partialFields,
      };
    }
    if (INTERNAL_ERROR_RE.test(clean)) {
      return {
        ok: false,
        reason: 'generation_internal_error',
        error: clean.slice(0, 200),
        reply: partialText,
        text: partialText,
        submission_state: hasPartial ? 'confirmed' : 'rejected',
        failure_stage: 'generation',
        failure_observed_after_ms: elapsed,
        turnCount,
        ...partialFields,
      };
    }
    if (SERVICE_UNAVAILABLE_RE.test(clean)) {
      return {
        ok: false,
        reason: 'generation_service_unavailable',
        error: clean.slice(0, 200),
        reply: partialText,
        text: partialText,
        submission_state: hasPartial ? 'confirmed' : 'rejected',
        failure_stage: 'generation',
        failure_observed_after_ms: elapsed,
        turnCount,
        ...partialFields,
      };
    }
    if (PERMISSION_RE.test(clean)) {
      return {
        ok: false,
        reason: 'permission_denied',
        error: clean.slice(0, 200),
        reply: partialText,
        text: partialText,
        submission_state: hasPartial ? 'confirmed' : 'rejected',
        failure_stage: 'generation',
        failure_observed_after_ms: elapsed,
        turnCount,
        ...partialFields,
      };
    }
    if (GEN_FAILED_RE.test(clean)) {
      return {
        ok: false,
        reason: 'generation_failed',
        error: clean.slice(0, 200),
        reply: partialText,
        text: partialText,
        submission_state: hasPartial ? 'confirmed' : 'rejected',
        failure_stage: 'generation',
        failure_observed_after_ms: elapsed,
        turnCount,
        ...partialFields,
      };
    }
    return null;
  }

  async _waitForTurnReply(page, preCount, timeoutMs) {
    const startedAt = Date.now();
    const deadline = startedAt + Math.max(5000, Number(timeoutMs || 180_000));

    let sawGenerating = false;
    let stableText = '';
    let stableHits = 0;

    while (Date.now() < deadline) {
      if (LOGIN_HOST_RE.test(page.url())) {
        return {
          ok: false,
          reason: 'auth_required',
          needs_human: true,
          error: 'AI Studio requires Google login',
          reply: '',
          text: '',
          submission_state: sawGenerating ? 'confirmed' : 'not_sent',
          failure_stage: 'authentication',
          failure_observed_after_ms: Date.now() - startedAt,
        };
      }
      const routeErr = this._checkErrorRoute(page.url());
      if (routeErr) {
        return {
          ...routeErr,
          reply: '',
          text: '',
          submission_state: sawGenerating ? 'confirmed' : 'ambiguous',
          failure_observed_after_ms: Date.now() - startedAt,
        };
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
        const classified = this._classifyErrorText(alertText, { startedAt, turnCount: snap.count });
        if (classified) return classified;
      }

      const stopVisible = await this._isGenerating(page);
      if (stopVisible) {
        sawGenerating = true;
        stableHits = 0;
        stableText = '';
      }

      if (snap.count > preCount && !stopVisible) {
        if (snap.text) {
          const inlineErr = snap.text.length <= 260
            ? this._classifyErrorText(snap.text, { startedAt, turnCount: snap.count })
            : null;
          if (snap.text === stableText) {
            stableHits += 1;
            const requiredHits = inlineErr ? 2 : 3;
            if (stableHits >= requiredHits) {
              return inlineErr || {
                ok: true,
                reason: 'completed',
                reply: snap.text,
                text: snap.text,
                submission_state: 'confirmed',
                turnCount: snap.count,
              };
            }
          } else {
            stableText = snap.text;
            stableHits = 1;
          }
        } else if (sawGenerating) {
          stableHits += 1;
          if (stableHits >= 4) {
            return {
              ok: false,
              reason: 'empty_reply',
              error: 'AI Studio finished generating with empty reply',
              reply: '',
              text: '',
              submission_state: 'confirmed',
              failure_stage: 'generation',
              failure_observed_after_ms: Date.now() - startedAt,
              turnCount: snap.count,
            };
          }
        }
      }

      await page.waitForTimeout(600);
    }

    // Timeout: salvage partial reply if available
    const snap = await this._readLatestModelTurn(page, preCount);
    const hasPartial = Boolean(snap.text);
    return {
      ok: false,
      reason: 'timeout',
      error: `AI Studio response timed out after ${timeoutMs}ms`,
      reply: snap.text,
      text: snap.text,
      partial: hasPartial,
      partial_reply: snap.text,
      partial_reply_chars: snap.text.length,
      can_resume_session: hasPartial,
      submission_state: sawGenerating || hasPartial ? 'confirmed' : 'ambiguous',
      failure_stage: 'timeout',
      failure_observed_after_ms: Date.now() - startedAt,
      turnCount: snap.count,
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
    const ackMediaTerms = _envBool('MCP_AISTUDIO_ACK_MEDIA_TERMS', false);
    const backdrop = page.locator('.cdk-overlay-backdrop-showing');
    for (let attempt = 0; attempt < 3; attempt += 1) {
      const hasBackdrop = await backdrop.first().isVisible().catch(() => false);
      const dialog = page.locator('mat-dialog-container, [role="dialog"]').first();
      const hasDialog = await dialog.isVisible().catch(() => false);
      if (!hasBackdrop && !hasDialog) return { ok: true };
      if (hasDialog) {
        const dlgText = ((await dialog.innerText().catch(() => '')) || '').trim();
        if (MEDIA_TERMS_RE.test(dlgText) && !ackMediaTerms) {
          return {
            ok: false,
            reason: 'media_terms_required',
            needs_human: true,
            error: 'AI Studio requires accepting Terms of Service / Media Terms (set MCP_AISTUDIO_ACK_MEDIA_TERMS=1 or accept manually)',
          };
        }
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
    return { ok: true };
  }

  async _clickRunButton(page) {
    const tryClick = async (loc) => {
      if (!loc || !(await loc.isVisible().catch(() => false))) return false;
      if (await loc.isDisabled({ timeout: 1000 }).catch(() => true)) return false;
      try {
        await loc.click({ timeout: 2500 });
        return true;
      } catch {
        // Floating bottom banners (e.g. .glue-cookie-notification-bar) can intercept pointer events;
        // dispatch native DOM click on the enabled Run button directly without interacting with the banner.
        return await loc.evaluate((el) => {
          if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
          el.click();
          return true;
        }).catch(() => false);
      }
    };
    if (await tryClick(page.locator(RUN_BTN_SEL).first())) return true;
    if (await tryClick(page.getByRole('button', { name: RUN_BTN_RE }).first())) return true;
    return false;
  }

  async _sendPromptOnPage(page, promptText, attachments = [], timeoutMs = 180_000) {
    const httpErrors = [];
    const onResponse = (resp) => {
      try {
        const status = resp.status();
        const rUrl = resp.url();
        if ((status === 401 || status === 403 || status === 429) && API_MONITOR_URL_RE.test(rUrl)) {
          httpErrors.push({ status, url: rUrl, at: Date.now() });
        }
      } catch {}
    };
    page.on('response', onResponse);
    try {
      const safeFiles = validateSafeAttachments(attachments);
      if (safeFiles.length > 0) {
        const fileInput = page.locator('input[type="file"]').first();
        if ((await fileInput.count().catch(() => 0)) === 0) {
          return {
            ok: false,
            reason: 'attach_input_not_found',
            error: 'AI Studio file upload input not found',
            reply: '',
            text: '',
            submission_state: 'not_sent',
            failure_stage: 'attachment',
            attachedCount: 0,
            url: page.url(),
          };
        }
        await fileInput.setInputFiles(safeFiles);
        const uploadDeadline = Date.now() + 15_000;
        while (Date.now() < uploadDeadline) {
          const uploading = await page.evaluate(() => {
            const sels = 'ms-prompt-input-wrapper mat-progress-spinner, ms-prompt-input-wrapper [role="progressbar"], ms-autosize-textarea mat-progress-spinner';
            return Array.from(document.querySelectorAll(sels)).some((el) => {
              const st = window.getComputedStyle(el);
              const r = el.getBoundingClientRect();
              return st && st.display !== 'none' && st.visibility !== 'hidden' && r.width > 0 && r.height > 0;
            });
          }).catch(() => false);
          if (!uploading) break;
          await page.waitForTimeout(250);
        }
      }

      const preSnap = await this._readLatestModelTurn(page, -1);
      const preCount = preSnap.count;

      const textbox = await this._findComposer(page, 15_000);
      const overlayRes = await this._dismissOverlays(page);
      if (!overlayRes.ok) {
        return {
          ...overlayRes,
          reply: '',
          text: '',
          submission_state: 'not_sent',
          failure_stage: 'auth',
          attachedCount: safeFiles.length,
          url: page.url(),
        };
      }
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

      const submitStartedAt = Date.now();
      const clicked = await this._clickRunButton(page);
      if (!clicked) {
        await page.keyboard.press(process.platform === 'darwin' ? 'Meta+Enter' : 'Control+Enter');
      }

      let res = await this._waitForTurnReply(page, preCount, timeoutMs);
      const postSubmitHttpErrors = httpErrors.filter((e) => e.at >= submitStartedAt);
      const subState = String(res.submission_state || '');
      const canOverrideHttp = (
        !res.ok
        && postSubmitHttpErrors.length > 0
        && !res.partial_reply
        && subState !== 'confirmed'
        && subState !== 'ambiguous'
        && subState !== 'unknown'
      );
      if (canOverrideHttp) {
        const lastHttp = postSubmitHttpErrors[postSubmitHttpErrors.length - 1];
        if (lastHttp.status === 429 && res.reason !== 'quota_exceeded') {
          res = {
            ...res,
            reason: 'quota_exceeded',
            error: `AI Studio HTTP 429 quota/rate limit (${lastHttp.url})`,
            submission_state: 'rejected',
            http_status: 429,
          };
        } else if ((lastHttp.status === 401 || lastHttp.status === 403) && res.reason !== 'permission_denied') {
          res = {
            ...res,
            reason: 'permission_denied',
            error: `AI Studio HTTP ${lastHttp.status} permission denied (${lastHttp.url})`,
            submission_state: 'rejected',
            http_status: lastHttp.status,
          };
        }
      }
      return { ...res, attachedCount: safeFiles.length, url: page.url() };
    } finally {
      page.off('response', onResponse);
    }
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
    _retriedPermission = false,
  } = {}) {
    const checked = validateTargetUrl(baseUrl, ['aistudio.google.com']);
    if (!checked.ok) {
      return { ok: false, reason: checked.reason, submission_state: 'not_sent', failure_stage: 'navigation', accountId, account_id: accountId };
    }
    const isRealAiStudio = /aistudio\.google\.com/i.test(checked.url);
    const { page, entry } = await pool.openIsolatedPage(accountId);
    let keptSid = '';
    let shouldRestartRetry = false;
    try {
      try {
        await page.goto(checked.url, { waitUntil: 'domcontentloaded', timeout: 25_000 });
      } catch (err) {
        return {
          ok: false,
          reason: 'navigate_error',
          error: err?.message || String(err),
          submission_state: 'not_sent',
          failure_stage: 'navigation',
          url: page.url() || checked.url,
          accountId,
          account_id: accountId,
        };
      }
      // 8s auth_required redirect debounce: allow Google SSO cookie auto-redirect to settle
      if (LOGIN_HOST_RE.test(page.url())) {
        const authDeadline = Date.now() + 8000;
        while (Date.now() < authDeadline && LOGIN_HOST_RE.test(page.url())) {
          await page.waitForTimeout(500);
        }
      }
      if (LOGIN_HOST_RE.test(page.url())) {
        return {
          ok: false,
          reason: 'auth_required',
          needs_human: true,
          error: 'AI Studio requires Google login',
          submission_state: 'not_sent',
          failure_stage: 'auth',
          url: page.url(),
          accountId,
          account_id: accountId,
        };
      }
      const navErr = this._checkErrorRoute(page.url(), accountId);
      if (navErr) return navErr;
      if (isRealAiStudio) {
        // Race AI Studio Angular shell + model picker hydration against delayed client-side OAuth redirect
        const hydrateDeadline = Date.now() + 12_000;
        while (Date.now() < hydrateDeadline) {
          if (LOGIN_HOST_RE.test(page.url()) || AISTUDIO_ERROR_ROUTE_RE.test(page.url())) break;
          const visiblePicker = await this._findVisibleModelPicker(page);
          if (visiblePicker) {
            const lbl = await this._readModelLabel(page);
            if (lbl) break;
          }
          await page.waitForTimeout(400);
        }
        if (LOGIN_HOST_RE.test(page.url())) {
          // Allow brief SSO auto-bounce if still on accounts.google.com
          const authBounceDeadline = Date.now() + 4000;
          while (Date.now() < authBounceDeadline && LOGIN_HOST_RE.test(page.url())) {
            await page.waitForTimeout(400);
          }
        }
        if (LOGIN_HOST_RE.test(page.url())) {
          return {
            ok: false,
            reason: 'auth_required',
            needs_human: true,
            error: 'AI Studio requires Google login',
            submission_state: 'not_sent',
            failure_stage: 'auth',
            url: page.url(),
            accountId,
            account_id: accountId,
          };
        }
        const hydrateErr = this._checkErrorRoute(page.url(), accountId);
        if (hydrateErr) return hydrateErr;
        await page.waitForTimeout(800);
      }
      const overlayRes = await this._dismissOverlays(page);
      if (!overlayRes.ok) {
        return {
          ...overlayRes,
          submission_state: 'not_sent',
          failure_stage: 'auth',
          url: page.url(),
          accountId,
          account_id: accountId,
        };
      }

      const modelRes = await this._selectModel(page, model, { failClosedIfMissing: isRealAiStudio });
      if (!modelRes.ok) {
        if (modelRes.reason === 'auth_required' || LOGIN_HOST_RE.test(page.url())) {
          return {
            ok: false,
            reason: 'auth_required',
            needs_human: true,
            error: 'AI Studio requires Google login',
            submission_state: 'not_sent',
            failure_stage: 'auth',
            url: page.url(),
            accountId,
            account_id: accountId,
          };
        }
        const modelRouteErr = this._checkErrorRoute(page.url(), accountId);
        if (modelRouteErr) return modelRouteErr;
        return {
          ok: false,
          reason: 'model_not_set',
          error: `AI Studio 模型切换失败（期望 ${model}，当前 ${modelRes.observed || 'unknown'}）`,
          submission_state: 'not_sent',
          failure_stage: 'model_settings',
          model,
          observed_model: modelRes.observed || '',
          model_verified: false,
          url: page.url(),
          accountId,
          account_id: accountId,
        };
      }

      const thinkRes = await this._selectThinking(page, thinking, { failClosedIfMissing: isRealAiStudio });
      if (!thinkRes.ok) {
        return {
          ok: false,
          reason: 'thinking_not_set',
          error: `AI Studio 思考等级切换失败（期望 ${thinking}，当前 ${thinkRes.observed || 'unknown'}）`,
          submission_state: 'not_sent',
          failure_stage: 'model_settings',
          model,
          thinking,
          observed_model: modelRes.observed || '',
          url: page.url(),
          accountId,
          account_id: accountId,
        };
      }

      const toolsRes = await this._applyToolToggles(page);
      if (!toolsRes.ok) {
        return {
          ok: false,
          reason: 'tools_not_set',
          error: 'AI Studio 工具开关未能按配置设置（Grounding 仍开启）',
          submission_state: 'not_sent',
          failure_stage: 'model_settings',
          model,
          observed_model: modelRes.observed || '',
          url: page.url(),
          accountId,
          account_id: accountId,
        };
      }

      let result = await this._sendPromptOnPage(page, String(promptText || ''), attachments, timeoutMs);

      // Restart account browser once on 401/403 permission_denied when not_sent/rejected
      if (
        !result.ok
        && !_retriedPermission
        && result.reason === 'permission_denied'
        && (result.submission_state === 'not_sent' || result.submission_state === 'rejected')
      ) {
        shouldRestartRetry = true;
      }

      if (!shouldRestartRetry) {
        // Post-run silent-downgrade verification
        const observedAfter = await this._readModelLabel(page);
        const observedModel = observedAfter || modelRes.observed || '';
        const modelVerified = observedModel ? _labelMatchesModel(observedModel, model) : null;
        if (result.ok && modelVerified === false) {
          result = {
            ...result,
            ok: false,
            reason: 'model_downgraded',
            error: `AI Studio 发生静默降级（期望 ${model}，实际 ${observedModel}）`,
            submission_state: 'confirmed',
            failure_stage: 'generation',
          };
        }

        const resumableError = Boolean(
          !result.ok
          && keepSession
          && result.can_resume_session
          && result.partial_reply
          && ['timeout', 'generation_internal_error', 'generation_service_unavailable'].includes(result.reason)
        );
        if (keepSession && (result.ok || resumableError)) {
          keptSid = `ais_${crypto.randomBytes(6).toString('hex')}`;
          this.sessions.set(keptSid, {
            page,
            accountId,
            model,
            createdAt: Date.now(),
            lastUsedAt: Date.now(),
          });
        }
        return {
          ...result,
          accountId,
          account_id: accountId,
          model,
          thinking,
          requestedModel: model,
          requestedThinking: thinking,
          observed_model: observedModel,
          model_verified: modelVerified,
          ...(keptSid ? { session_id: keptSid, keep_session: true, resumable: resumableError } : {}),
        };
      }
    } finally {
      if (!keptSid && !page.isClosed()) {
        await page.close().catch(() => {});
      }
      pool.releaseWork(entry);
    }

    if (shouldRestartRetry) {
      await this.closeAccountSessions(accountId);
      await pool.closeAccount(accountId);
      return await this.runWeb(pool, {
        promptText,
        attachments,
        accountId,
        model,
        thinking,
        timeoutMs,
        keepSession,
        baseUrl,
        _retriedPermission: true,
      });
    }
  }

  async followup(pool, { sessionId = '', promptText = '', timeoutMs = 180_000, attachments = [] } = {}) {
    const sid = String(sessionId || '').trim();
    const sess = this.sessions.get(sid);
    if (!sess || sess.page.isClosed()) {
      this.sessions.delete(sid);
      return {
        ok: false,
        reason: 'session_gone',
        submission_state: 'not_sent',
        failure_stage: 'navigation',
        session_id: sid,
      };
    }
    const entry = await pool.getContext(sess.accountId);
    entry.activeWork += 1;
    try {
      sess.lastUsedAt = Date.now();
      const result = await this._sendPromptOnPage(sess.page, String(promptText || ''), attachments, timeoutMs);
      const resumableError = Boolean(
        !result.ok
        && result.can_resume_session
        && result.partial_reply
        && ['timeout', 'generation_internal_error', 'generation_service_unavailable'].includes(result.reason)
      );
      const fatalSessionError = Boolean(
        !result.ok
        && ['auth_required', 'permission_denied', 'media_terms_required', 'session_gone'].includes(result.reason)
      );
      if (fatalSessionError) {
        this.sessions.delete(sid);
        if (!sess.page.isClosed()) await sess.page.close().catch(() => {});
      }
      return {
        ...result,
        accountId: sess.accountId,
        account_id: sess.accountId,
        model: sess.model || 'Pro',
        session_id: sid,
        keep_session: !fatalSessionError,
        ...(resumableError ? { resumable: true } : {}),
      };
    } catch (err) {
      this.sessions.delete(sid);
      if (!sess.page.isClosed()) await sess.page.close().catch(() => {});
      return {
        ok: false,
        reason: 'followup_error',
        error: String(err?.message || err),
        submission_state: 'ambiguous',
        failure_stage: 'generation',
        accountId: sess.accountId,
        account_id: sess.accountId,
        session_id: sid,
        keep_session: false,
      };
    } finally {
      pool.releaseWork(entry);
    }
  }
}
