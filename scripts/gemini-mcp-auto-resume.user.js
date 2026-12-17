// ==UserScript==
// @name         Gemini Web MCP 自动续接 (Web AI Local MCP Auto-Resume)
// @namespace    https://github.com/729-chazi/web-ai-local-mcp
// @version      1.7.6
// @description  监听 Gemini 网页端自动唤醒回合末尾的 [NEED_MCP_RESUME] 暗号自动续接，支持发送前自动附带 @Web AI Local MCP 蓝标、模型锁定（默认锁定 Neon 高，可按需修改目标模型）、自动点击 MCP 工具调用权限确认（优先「始终允许」，回退「允许一次」/「允许」），并支持后台标签页交由本机无头 Chrome 守护自动续接。
// @author       web-ai-local-mcp
// @match        https://gemini.google.com/*
// @grant        GM_xmlhttpRequest
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-idle
// ==/UserScript==

(() => {
  'use strict';

  const CONFIG = {
    sentinel: '[NEED_MCP_RESUME]',
    appMentionName: 'Web AI Local MCP',
    resumeSuffix: '继续',
    localBridgeOrigin: 'http://127.0.0.1:8765',
    pollIntervalMs: 1500,
    cooldownMs: 10000,
    maxConsecutive: 30,
    storageKey: 'web_ai_local_mcp_auto_resume_enabled',
    autoMentionStorageKey: 'web_ai_local_mcp_auto_mention_enabled',
    autoApproveStorageKey: 'web_ai_local_mcp_auto_approve_enabled',
    modelLockStorageKey: 'web_ai_local_mcp_model_lock_enabled',
    modelLockTargetStorageKey: 'web_ai_local_mcp_model_lock_target',
    modelLockMigratedStorageKey: 'web_ai_local_mcp_model_lock_migrated_v176',
    defaultModelLockTarget: 'Neon 高',
    modelLockCooldownMs: 6000,
    autoApproveCooldownMs: 650,
    autoApproveButtonRetryMs: 4000,
  };

  let enabled = localStorage.getItem(CONFIG.storageKey) !== 'false';
  let autoMentionEnabled = localStorage.getItem(CONFIG.autoMentionStorageKey) !== 'false';
  let autoApproveEnabled = localStorage.getItem(CONFIG.autoApproveStorageKey) !== 'false';
  let modelLockEnabled = localStorage.getItem(CONFIG.modelLockStorageKey) !== 'false';
  let storedModelLockTarget = (localStorage.getItem(CONFIG.modelLockTargetStorageKey) || '').trim();
  if (!localStorage.getItem(CONFIG.modelLockMigratedStorageKey)) {
    const lowerTarget = storedModelLockTarget.toLowerCase();
    if (lowerTarget === 'pro' || lowerTarget === 'neon') {
      storedModelLockTarget = CONFIG.defaultModelLockTarget;
      localStorage.setItem(CONFIG.modelLockTargetStorageKey, storedModelLockTarget);
    }
    localStorage.setItem(CONFIG.modelLockMigratedStorageKey, '1');
  }
  let modelLockTarget = storedModelLockTarget || CONFIG.defaultModelLockTarget;
  let consecutiveCount = 0;
  let autoApproveCount = 0;
  let modelLockSwitchCount = 0;
  let lastTriggerAt = 0;
  let lastAutoApproveAt = 0;
  let lastModelLockAttemptAt = 0;
  let lastHandledFingerprint = '';
  let lastPathname = location.pathname;
  let awaitingPostSwitchSnapshot = false;
  let pendingStableFingerprint = '';
  let pendingStableTicks = 0;
  let isTriggering = false;
  let isAutoMentionSending = false;
  let inFlightModelLockPromise = null;
  let passiveNotFoundKey = '';
  let passiveNotFoundCount = 0;
  let blockedModelLockKey = '';
  let wasGenerating = false;
  let mutationTimer = null;
  let approveMutationTimer = null;
  let approveCooldownTimer = null;
  let autoApproveFeedbackTimer = null;
  let modelLockFeedbackTimer = null;
  let modelLockToastTimer = null;
  let autoMentionInterceptorsInstalled = false;
  const clickedApproveButtons = new WeakMap();

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function localBridgePost(path, payload, timeoutMs = 8000) {
    return new Promise((resolve) => {
      if (typeof GM_xmlhttpRequest !== 'function') {
        resolve({ ok: false, reason: 'no_gm_xhr' });
        return;
      }
      try {
        GM_xmlhttpRequest({
          method: 'POST',
          url: `${CONFIG.localBridgeOrigin}${path}`,
          headers: { 'Content-Type': 'application/json' },
          data: JSON.stringify(payload),
          timeout: timeoutMs,
          onload: (resp) => {
            try {
              resolve(JSON.parse(resp.responseText || '{}'));
            } catch {
              resolve({ ok: false, reason: 'bad_json' });
            }
          },
          onerror: () => resolve({ ok: false, reason: 'network_error' }),
          ontimeout: () => resolve({ ok: false, reason: 'timeout' }),
        });
      } catch {
        resolve({ ok: false, reason: 'gm_error' });
      }
    });
  }

  const EMAIL_IN_TEXT_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/;

  function detectCurrentGoogleEmail() {
    const selectors = [
      'a[href*="accounts.google.com/SignOutOptions"]',
      'a[href*="accounts.google.com"][aria-label*="@"]',
      'header a[aria-label*="Google"][aria-label*="@"]',
      '#gb a[aria-label*="Google"][aria-label*="@"]',
      '[role="banner"] a[aria-label*="Google"][aria-label*="@"]',
      'header button[aria-label*="Google"][aria-label*="@"]',
      '#gb button[aria-label*="Google"][aria-label*="@"]',
      '[role="banner"] button[aria-label*="Google"][aria-label*="@"]',
    ];
    for (const sel of selectors) {
      const nodes = document.querySelectorAll(sel);
      for (const n of nodes) {
        if (n.closest && n.closest('main, [role="main"], chat-window, model-response, user-query')) {
          continue;
        }
        const label = String(n.getAttribute('aria-label') || n.getAttribute('title') || '');
        const m = label.match(EMAIL_IN_TEXT_RE);
        if (m) return m[0].toLowerCase();
      }
    }
    return '';
  }

  function reportCurrentSession(opts = {}) {
    if (!/^\/(?:u\/\d+\/)?app\/[A-Za-z0-9_-]+/.test(location.pathname)) return;
    localBridgePost(
      '/activity/watcher/register',
      {
        url: location.href,
        title: document.title || '',
        account_email: detectCurrentGoogleEmail(),
        reset_backoff: Boolean(opts && opts.resetBackoff),
        lock_model: modelLockEnabled ? modelLockTarget : '',
      },
      3500
    );
  }

  function isVisible(el) {
    if (!el || el.nodeType !== 1 || !el.isConnected) return false;
    const style = getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') <= 0) {
      return false;
    }
    if (document.hidden) return true;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function isGenerating() {
    const stopSelectors = [
      'button[aria-label*="Stop" i]',
      'button[aria-label*="停止"]',
      'button[mattooltip*="Stop" i]',
      'button[mattooltip*="停止"]',
      '.stop-icon',
    ];
    for (const sel of stopSelectors) {
      const nodes = document.querySelectorAll(sel);
      for (const n of nodes) {
        if (isVisible(n)) return true;
      }
    }
    return false;
  }

  function getLatestModelResponse() {
    const selectors = [
      'model-response',
      '[data-message-author-role="model"]',
      '.response-container',
      '.model-response-text',
    ];
    for (const sel of selectors) {
      const list = Array.from(document.querySelectorAll(sel)).filter((el) => isVisible(el));
      if (list.length > 0) {
        const last = list[list.length - 1];
        const text = (last.innerText || last.textContent || '').trim();
        return { count: list.length, text, element: last };
      }
    }
    return null;
  }

  function findComposer() {
    const selectors = [
      'rich-textarea div.ql-editor[contenteditable="true"]',
      'input-container div.ql-editor[contenteditable="true"]',
      'main div.ql-editor[contenteditable="true"]',
      'main [role="textbox"][contenteditable="true"]',
      'main textarea[aria-label]',
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (el && isVisible(el) && !el.closest('mat-dialog-container, [role="dialog"], nav, aside')) {
        return el;
      }
    }
    return null;
  }

  function findSendButton() {
    const selectors = [
      'button.send-button',
      'button[aria-label*="Send" i]',
      'button[aria-label*="发送"]',
      'button[mattooltip*="Send" i]',
      'button[mattooltip*="发送"]',
    ];
    for (const sel of selectors) {
      const btns = Array.from(document.querySelectorAll(sel));
      for (const btn of btns) {
        if (isVisible(btn) && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true') {
          return btn;
        }
      }
    }
    return null;
  }

  function findMentionOption(appName) {
    const target = appName.toLowerCase();
    const selectors = [
      '[role="listbox"] [role="option"]',
      '[role="menu"] [role="menuitem"]',
      '.mat-mdc-option',
      '.cdk-overlay-container button',
      '.cdk-overlay-container [role="option"]',
    ];
    for (const sel of selectors) {
      const items = Array.from(document.querySelectorAll(sel));
      for (const item of items) {
        if (!isVisible(item)) continue;
        const txt = (item.innerText || item.textContent || '').trim().toLowerCase();
        if (txt.includes(target)) return item;
      }
    }
    return null;
  }

  function insertTextIntoComposer(composer, text) {
    composer.focus();
    if (composer.tagName === 'TEXTAREA' || composer.tagName === 'INPUT') {
      composer.value = (composer.value || '') + text;
      composer.dispatchEvent(new Event('input', { bubbles: true }));
      return;
    }
    const beforeText = getComposerText(composer);
    let ok = false;
    try {
      ok = document.execCommand('insertText', false, text);
    } catch (_) {
      ok = false;
    }
    if (!ok || getComposerText(composer) === beforeText) {
      const targetPara = composer.querySelector('p:last-of-type') || composer;
      const sel = window.getSelection();
      if (sel && sel.rangeCount > 0 && composer.contains(sel.anchorNode)) {
        const range = sel.getRangeAt(0);
        range.deleteContents();
        const node = document.createTextNode(text);
        range.insertNode(node);
        range.setStartAfter(node);
        range.collapse(true);
        sel.removeAllRanges();
        sel.addRange(range);
      } else {
        targetPara.appendChild(document.createTextNode(text));
      }
      composer.dispatchEvent(new InputEvent('beforeinput', { bubbles: true, inputType: 'insertText', data: text }));
      composer.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
    }
  }

  function clearComposer(composer) {
    composer.focus();
    if (composer.tagName === 'TEXTAREA' || composer.tagName === 'INPUT') {
      composer.value = '';
      composer.dispatchEvent(new Event('input', { bubbles: true }));
      return;
    }
    const sel = window.getSelection();
    if (sel) {
      const range = document.createRange();
      range.selectNodeContents(composer);
      sel.removeAllRanges();
      sel.addRange(range);
      let deleted = false;
      try {
        deleted = document.execCommand('delete', false);
      } catch (_) {
        deleted = false;
      }
      if (!deleted && (composer.innerText || '').trim()) {
        range.deleteContents();
        composer.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'deleteContentBackward' }));
      }
    }
  }

  const BLOCKER_PROMPT_RE = /(?:请先登录|请提供|请告诉我|需要你手动|请手动|请确认后再|请先在设置面板)/;
  const EXPLICIT_RESUME_PROMPT_RE =
    /(?:请|麻烦|直接|回复|发送|输入|等待|切回|未挂载|没有挂载|无法调用)[^。！？!?]{0,40}(?:(?:继续|续接|重新挂载|唤醒)[^。！？!?]{0,24}@?Web AI Local MCP|@?Web AI Local MCP[^。！？!?]{0,24}(?:继续|续接|重新挂载|唤醒))/i;
  const UNMOUNTED_MCP_RE =
    /(?:未挂载|没有挂载|无法调用|需要重新挂载|自动唤醒回合)[^。！？!?]{0,30}(?:本地工具|本地\s*MCP|Web AI Local MCP)/i;

  function hasStandaloneSentinel(text) {
    if (!text) return false;
    const lines = text
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter((line) => line.length > 0);
    if (lines.length === 0) return false;
    // 检查末尾 5 条非空行，兼容反引号/加粗/列表符包裹的 [NEED_MCP_RESUME] 与状态条遮挡
    const tailLines = lines.slice(-5);
    const stripDecor = (l) => l.replace(/^[\s>*_`~•\-]+|[\s*_`~。！!.]+$/g, '').trim();
    if (tailLines.some((line) => stripDecor(line) === CONFIG.sentinel)) return true;
    // 兼容未带严格暗号但明确提示「未挂载本地工具 / 回复继续 @Web AI Local MCP」的回复
    const tailBlock = tailLines.join(' ').slice(-420);
    if (BLOCKER_PROMPT_RE.test(tailBlock)) return false;
    return EXPLICIT_RESUME_PROMPT_RE.test(tailBlock) || UNMOUNTED_MCP_RE.test(tailBlock);
  }

  function getComposerText(composer) {
    if (!composer) return '';
    if (composer.tagName === 'TEXTAREA' || composer.tagName === 'INPUT') {
      return String(composer.value || '').trim();
    }
    return String(composer.innerText || composer.textContent || '').trim();
  }

  const MODEL_PICKER_KNOWN_RE =
    /(?:^|[^a-z0-9])(?:fast|thinking|neon|carbon|hydrogen|pro|flash|ultra|gemini|2\.5|3\.0|3\.1|4\.0)(?:$|[^a-z0-9])|(?:快速|思考|推理|模型)/i;
  const MODEL_PICKER_FORBIDDEN_RE =
    /(?:send|stop|upload|attach|settings|sign\s*out|delete|share|new\s*chat|rename|pin|help|feedback|upgrade|subscribe|account|profile|conversation|more\s*options|发送|停止|上传|附件|设置|退出|删除|分享|新对话|重命名|帮助|反馈|升级|订阅|账号|账户|更多|选项)/i;
  const MODEL_UPGRADE_RE = /(?:upgrade|subscribe|升级|订阅)/i;

  function parseModelTarget(target) {
    const clean = String(target || '').replace(/\s+/g, ' ').trim();
    if (!clean) return { full: '', baseModel: '', thinkingLevel: '', levelAliases: [] };
    const levelMap = {
      '高': ['高', 'high'],
      high: ['高', 'high'],
      '中': ['中', 'medium'],
      medium: ['中', 'medium'],
      '低': ['低', 'low'],
      low: ['低', 'low'],
    };
    const m = clean.match(/^(.*?)\s+(高|中|低|high|medium|low)$/i);
    if (m && m[1].trim()) {
      const k = m[2].toLowerCase();
      const thinkingLevel = k === 'high' || k === '高' ? '高' : k === 'medium' || k === '中' ? '中' : '低';
      return { full: clean, baseModel: m[1].trim(), thinkingLevel, levelAliases: levelMap[k] || [m[2]] };
    }
    return { full: clean, baseModel: clean, thinkingLevel: '', levelAliases: [] };
  }

  function matchesModelName(text, target) {
    const matchesToken = (txt, tok) => {
      const cleanText = String(txt || '').replace(/\s+/g, ' ').trim();
      const cleanToken = String(tok || '').replace(/\s+/g, ' ').trim();
      if (!cleanText || !cleanToken) return false;
      if (/^[a-z0-9._+-]+$/i.test(cleanToken)) {
        const escaped = cleanToken.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        return new RegExp(`(?:^|[^a-z0-9])${escaped}(?:$|[^a-z0-9])`, 'i').test(cleanText);
      }
      if (/^[\u4e00-\u9fff]+$/.test(cleanToken)) {
        const escaped = cleanToken.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        return new RegExp(`(?:^|[^a-z0-9\\u4e00-\\u9fff])${escaped}(?:$|[^a-z0-9\\u4e00-\\u9fff])`).test(cleanText);
      }
      return cleanText.toLowerCase().includes(cleanToken.toLowerCase());
    };
    if (Array.isArray(target)) {
      return target.some((item) => matchesToken(text, item));
    }
    const clean = String(target || '').replace(/\s+/g, ' ').trim();
    if (!clean) return false;
    const m = clean.match(/^(.*?)\s+(高|中|低|high|medium|low)$/i);
    if (!m || !m[1].trim()) {
      return matchesToken(text, clean);
    }
    const baseModel = m[1].trim();
    if (!matchesToken(text, baseModel)) return false;
    const k = m[2].toLowerCase();
    if (k === 'high' || k === '高') return ['高', 'high'].some((al) => matchesToken(text, al));
    if (k === 'medium' || k === '中') return ['中', 'medium'].some((al) => matchesToken(text, al));
    return !['高', 'high', '中', 'medium'].some((al) => matchesToken(text, al));
  }

  function hasVisibleOverlay() {
    const selectors = [
      'gem-menu',
      '.cdk-overlay-pane',
      '[role="menu"]',
      '[role="dialog"]',
      '[role="listbox"]',
      'mat-dialog-container',
    ];
    for (const sel of selectors) {
      for (const el of document.querySelectorAll(sel)) {
        if (isVisible(el)) return true;
      }
    }
    return false;
  }

  function isComposerFocusedOrNonEmpty() {
    const composer = findComposer();
    if (!composer) return false;
    if (getComposerText(composer).length > 0) return true;
    const active = document.activeElement;
    return Boolean(active && (active === composer || composer.contains(active)));
  }

  function resetPassiveNotFoundBackoff() {
    passiveNotFoundKey = '';
    passiveNotFoundCount = 0;
    blockedModelLockKey = '';
  }

  function unwrapPickerButton(el) {
    if (!el) return null;
    if ((el.tagName || '').toUpperCase() === 'BUTTON') return el;
    const inner = el.querySelector && el.querySelector('button');
    if (inner) {
      if (isVisible(inner) && !inner.disabled && inner.getAttribute('aria-disabled') !== 'true') {
        return inner;
      }
      return null;
    }
    return el;
  }

  function findModelPickerButton() {
    const controlBar = document.getElementById('web-ai-local-mcp-control-bar');
    const explicitSelectors = [
      '[data-test-id="bard-mode-menu-button"]',
      'bard-mode-switcher button',
      '[data-test-id*="model-picker" i] button',
      '[data-test-id*="mode-switcher" i] button',
      'button.input-area-switch',
    ];
    for (const sel of explicitSelectors) {
      for (const btn of document.querySelectorAll(sel)) {
        if (!btn || (controlBar && controlBar.contains(btn))) continue;
        if (!isVisible(btn) || btn.disabled || btn.getAttribute('aria-disabled') === 'true') continue;
        if (btn.closest('model-response, user-query, nav, aside, mat-dialog-container, [role="dialog"]')) continue;
        const resolved = unwrapPickerButton(btn);
        if (resolved) return resolved;
      }
    }

    const fallbackSelectors = [
      'input-container button',
      'input-area-v2 button',
      'header button',
      'top-bar-actions button',
      'main button[aria-haspopup]',
      'main button[aria-expanded]',
    ];
    for (const sel of fallbackSelectors) {
      for (const btn of document.querySelectorAll(sel)) {
        if (!btn || (controlBar && controlBar.contains(btn))) continue;
        if (!isVisible(btn) || btn.disabled || btn.getAttribute('aria-disabled') === 'true') continue;
        if (
          btn.closest(
            'model-response, user-query, nav, aside, mat-dialog-container, [role="dialog"], ' +
              '[data-test-id*="conversation" i], [data-test-id*="chat-title" i], [data-test-id*="account" i]'
          )
        ) {
          continue;
        }
        const hasPopup = btn.hasAttribute('aria-haspopup') || btn.hasAttribute('aria-expanded');
        if (!hasPopup) continue;
        const txt = getCleanButtonText(btn);
        const aria = String(btn.getAttribute('aria-label') || '').trim();
        const combined = `${txt} ${aria}`.trim();
        if (!combined || combined.length > 64) continue;
        if (MODEL_PICKER_FORBIDDEN_RE.test(combined)) continue;
        if (MODEL_PICKER_KNOWN_RE.test(combined)) return btn;
      }
    }
    return null;
  }

  const BLOCK_LINE_TAGS = new Set([
    'DIV',
    'P',
    'LI',
    'H1',
    'H2',
    'H3',
    'H4',
    'H5',
    'H6',
    'SECTION',
    'ARTICLE',
    'HEADER',
    'FOOTER',
  ]);

  function getCleanMenuLines(root) {
    if (!root) return [];
    const chunks = [];
    const walk = (node) => {
      if (!node) return;
      if (node.nodeType === 3) {
        chunks.push(node.nodeValue || '');
        return;
      }
      if (node.nodeType !== 1) return;
      const el = node;
      const tag = (el.tagName || '').toUpperCase();
      if (tag === 'BR') {
        chunks.push('\n');
        return;
      }
      const cls = typeof el.className === 'string' ? el.className : '';
      if (
        el.hidden ||
        el.getAttribute('aria-hidden') === 'true' ||
        el.getAttribute('role') === 'img' ||
        tag === 'MAT-ICON' ||
        tag === 'SVG' ||
        tag === 'STYLE' ||
        tag === 'SCRIPT' ||
        (cls && ICON_CLASS_RE.test(cls))
      ) {
        return;
      }
      let isBlock = BLOCK_LINE_TAGS.has(tag);
      if (typeof getComputedStyle === 'function') {
        try {
          const st = getComputedStyle(el);
          if (st && (st.display === 'none' || st.visibility === 'hidden')) return;
          const disp = String((st && st.display) || '').toLowerCase();
          if (/^(?:block|flex|grid|list-item|table|table-row|flow-root)$/.test(disp)) {
            isBlock = true;
          }
        } catch (_) {}
      }
      if (isBlock) chunks.push('\n');
      for (const child of el.childNodes || []) walk(child);
      if (isBlock) chunks.push('\n');
    };
    walk(root);
    return chunks
      .join('')
      .split(/\r?\n/)
      .map((ln) => ln.replace(/\s+/g, ' ').trim())
      .filter((ln) => ln.length > 0);
  }

  function findModelMenuOption(target) {
    const needles = (Array.isArray(target) ? target : [target])
      .map((item) => String(item || '').replace(/\s+/g, ' ').trim())
      .filter(Boolean);
    if (needles.length === 0) return null;
    const matchesNeedles = (txt) => needles.some((n) => matchesModelName(txt, n));
    const exactNeedles = (txt) => {
      const lo = String(txt || '').replace(/\s+/g, ' ').trim().toLowerCase();
      return Boolean(lo) && needles.some((n) => lo === n.toLowerCase());
    };
    const descFirstLineRe =
      /(?:^|[^a-z0-9])(?:fast|thinking|neon|carbon|hydrogen|pro|flash|ultra|2\.5|3\.0|3\.1|4\.0)(?:$|[^a-z0-9])|(?:快速|思考|推理)/i;
    const selectors = [
      'gem-menu gem-menu-item',
      'gem-menu [role="menuitemradio"]',
      'gem-menu [role="menuitem"]',
      '.cdk-overlay-container [role="menuitemradio"]',
      '.cdk-overlay-container [role="menuitem"]',
      '.cdk-overlay-container [role="option"]',
      '.cdk-overlay-container .mat-mdc-menu-item',
      '.cdk-overlay-container button',
      '[role="menu"] [role="menuitem"]',
      '[role="menu"] [role="menuitemradio"]',
      '[role="listbox"] [role="option"]',
    ];
    const matches = [];
    const seen = new Set();
    for (const sel of selectors) {
      for (const item of document.querySelectorAll(sel)) {
        if (!item || seen.has(item)) continue;
        seen.add(item);
        if (!isVisible(item)) continue;
        if (item.disabled || item.getAttribute('aria-disabled') === 'true') continue;
        const dtid = String(item.getAttribute('data-test-id') || '').toLowerCase();
        const modeId = String(item.getAttribute('data-mode-id') || '').toLowerCase();
        if (dtid.includes('upsell') || modeId.includes('upsell')) continue;
        const lines = getCleanMenuLines(item);
        const firstLine = lines[0] || '';
        const sublabelEl = item.querySelector && item.querySelector('.sublabel');
        const subLine = sublabelEl ? getCleanMenuLines(sublabelEl).join(' ').trim() : lines[1] || '';
        const txt = lines.length > 0 ? lines.join(' ') : getCleanButtonText(item);
        const aria = String(item.getAttribute('aria-label') || '').trim();
        const combined = `${txt} ${aria}`.trim();
        if (!combined || MODEL_UPGRADE_RE.test(combined)) continue;

        const isShortModelSublabel =
          Boolean(subLine) &&
          subLine.length <= 28 &&
          !/[。！？!?]|\.(?:\s|$)/.test(subLine) &&
          !descFirstLineRe.test(firstLine);

        let tier = 99;
        let matchLen = firstLine.length || combined.length;
        if (firstLine && exactNeedles(firstLine)) {
          tier = 1;
          matchLen = firstLine.length;
        } else if (firstLine && matchesNeedles(firstLine)) {
          tier = 2;
          matchLen = firstLine.length;
        } else if (isShortModelSublabel && exactNeedles(subLine)) {
          tier = 3;
          matchLen = subLine.length;
        } else if (isShortModelSublabel && matchesNeedles(subLine)) {
          tier = 4;
          matchLen = subLine.length;
        } else if (!firstLine && matchesNeedles(combined)) {
          // 仅当菜单项无可见标题文本（如纯 aria-label 项）时才回退到 combined，绝不因长描述副标题包含关键词误切错模型
          tier = 5;
          matchLen = combined.length;
        } else {
          continue;
        }
        matches.push({ item, tier, titleLen: matchLen, len: combined.length });
      }
    }
    if (matches.length === 0) return null;
    matches.sort((a, b) => a.tier - b.tier || a.titleLen - b.titleLen || a.len - b.len);
    return matches[0].item;
  }

  async function closeOpenOverlaysEscape(picker = null) {
    const targets = [];
    for (const sel of ['gem-menu', '[role="menu"]', '.cdk-overlay-pane']) {
      for (const el of document.querySelectorAll(sel)) {
        if (isVisible(el)) targets.push(el);
      }
    }
    const active =
      document.activeElement && document.activeElement !== document.body
        ? document.activeElement
        : document.body || document;
    targets.push(active);
    for (const targetEl of targets) {
      for (const type of ['keydown', 'keyup']) {
        try {
          targetEl.dispatchEvent(
            new KeyboardEvent(type, {
              key: 'Escape',
              code: 'Escape',
              keyCode: 27,
              which: 27,
              bubbles: true,
              cancelable: true,
            })
          );
        } catch (_) {}
      }
    }
    // 半屏 <gem-menu> 不响应合成 Escape，点击可见遮罩层并等待退场动画后再判断是否仍需收起按钮，避免二次点开
    for (const bd of document.querySelectorAll('.cdk-overlay-backdrop')) {
      if (isVisible(bd)) {
        try {
          bd.click();
        } catch (_) {}
      }
    }
    await sleep(120);
    const stillOpen = Array.from(document.querySelectorAll('gem-menu, [role="menu"]')).some((el) => isVisible(el));
    if (stillOpen && picker && isVisible(picker)) {
      try {
        picker.click();
      } catch (_) {}
    }
  }

  function getCurrentModelPickerLabel() {
    const picker = findModelPickerButton();
    if (!picker) return '';
    return `${getCleanButtonText(picker)} ${picker.getAttribute('aria-label') || ''}`.trim();
  }

  function isCurrentModelLocked() {
    if (!modelLockEnabled || !modelLockTarget) return true;
    const label = getCurrentModelPickerLabel();
    return Boolean(label && matchesModelName(label, modelLockTarget));
  }

  function showModelLockBlockedWarning(status = '') {
    const picker = findModelPickerButton();
    const curText = picker ? getCleanButtonText(picker) : '';
    updateModelLockBtn(`锁模型：已拦截（非${modelLockTarget}）`, true);
    if (modelLockFeedbackTimer !== null) clearTimeout(modelLockFeedbackTimer);
    modelLockFeedbackTimer = setTimeout(() => {
      modelLockFeedbackTimer = null;
      updateModelLockBtn();
    }, 4500);

    if (!document.body) return;
    const toastId = 'web-ai-local-mcp-model-lock-toast';
    let toast = document.getElementById(toastId);
    if (!toast) {
      toast = document.createElement('div');
      toast.id = toastId;
      toast.style.cssText = [
        'position:fixed',
        'right:18px',
        'bottom:58px',
        'z-index:2147483641',
        'max-width:380px',
        'padding:10px 14px',
        'border-radius:12px',
        'border:1px solid rgba(248,113,113,0.9)',
        'background:rgba(127,29,29,0.94)',
        'color:#fef2f2',
        'font-size:12px',
        'line-height:1.5',
        'cursor:pointer',
        'box-shadow:0 8px 24px rgba(0,0,0,0.36)',
        'backdrop-filter:blur(8px)',
        'font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif',
      ].join(';');
      toast.addEventListener('click', () => {
        if (modelLockToastTimer !== null) {
          clearTimeout(modelLockToastTimer);
          modelLockToastTimer = null;
        }
        toast.remove();
      });
      document.body.appendChild(toast);
    }
    const curDesc = curText ? `「${curText}」` : '未知模型';
    const reasonTag = status ? `（${status}）` : '';
    toast.textContent = `已拦截发送：当前模型为${curDesc}，无法切回锁定的「${modelLockTarget}」${reasonTag}。如需放行请关闭「锁模型」或 Shift+点击修改目标模型。`;
    if (modelLockToastTimer !== null) clearTimeout(modelLockToastTimer);
    modelLockToastTimer = setTimeout(() => {
      modelLockToastTimer = null;
      const el = document.getElementById(toastId);
      if (el) el.remove();
    }, 6500);
  }

  async function ensureLockedModel(opts = {}) {
    const force = Boolean(opts && opts.force);
    if (!modelLockEnabled || !modelLockTarget) return { ok: true, status: 'disabled' };
    while (inFlightModelLockPromise) {
      if (!force) return { ok: false, status: 'busy' };
      try {
        await inFlightModelLockPromise;
      } catch (_) {}
      if (!modelLockEnabled || !modelLockTarget) return { ok: true, status: 'disabled' };
    }

    const now = Date.now();
    const notFoundKey = `${location.pathname}::${modelLockTarget.toLowerCase()}`;
    if (!force) {
      if (now - lastModelLockAttemptAt < CONFIG.modelLockCooldownMs) {
        return { ok: true, status: 'cooldown' };
      }
      if (passiveNotFoundKey === notFoundKey && passiveNotFoundCount >= 2) {
        return { ok: false, status: 'paused_not_found' };
      }
      if (isComposerFocusedOrNonEmpty() || hasVisibleOverlay()) {
        return { ok: true, status: 'deferred_user_active' };
      }
    }

    const picker = findModelPickerButton();
    if (!picker) return { ok: false, status: 'no_picker' };
    const currentLabel = `${getCleanButtonText(picker)} ${picker.getAttribute('aria-label') || ''}`.trim();
    if (matchesModelName(currentLabel, modelLockTarget)) {
      resetPassiveNotFoundBackoff();
      return { ok: true, status: 'already_locked' };
    }

    function findThinkingSubmenuTrigger() {
      const explicit = document.querySelector('gem-menu-item[value="thinking_level"]');
      if (isVisible(explicit) && !explicit.disabled && explicit.getAttribute('aria-disabled') !== 'true') {
        return explicit;
      }
      for (const el of document.querySelectorAll('gem-menu gem-menu-item[aria-haspopup="true"], .cdk-overlay-container [role="menuitem"][aria-haspopup="true"]')) {
        if (!isVisible(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
        const txt = getCleanMenuLines(el).join(' ') || getCleanButtonText(el) || String(el.getAttribute('aria-label') || '');
        if (/(?:思考等级|thinking\s*level)/i.test(txt)) return el;
      }
      return null;
    }

    async function waitForMenuOption(needle, timeoutMs = 1500) {
      let picked = null;
      const deadline = Date.now() + timeoutMs;
      while (Date.now() < deadline) {
        await sleep(90);
        picked = findModelMenuOption(needle);
        if (picked) break;
      }
      return picked;
    }

    lastModelLockAttemptAt = now;
    const run = (async () => {
      try {
        const parsedTarget = parseModelTarget(modelLockTarget);
        picker.click();
        let picked = await waitForMenuOption(modelLockTarget, parsedTarget.thinkingLevel ? 600 : 1500);
        if (!picked && parsedTarget.thinkingLevel) {
          const basePicked = await waitForMenuOption(parsedTarget.baseModel, 1000);
          if (basePicked) {
            const baseAlready = basePicked.getAttribute('aria-checked') === 'true' || basePicked.classList.contains('selected');
            if (!baseAlready) {
              clickApproveElement(basePicked);
              await sleep(320);
              const stillOpen = Array.from(document.querySelectorAll('gem-menu, [role="menu"]')).some((el) => isVisible(el));
              if (!stillOpen) {
                const reopenPicker = findModelPickerButton() || picker;
                reopenPicker.click();
                await sleep(200);
              }
            }
            let subTrigger = null;
            const subDeadline = Date.now() + 1200;
            while (Date.now() < subDeadline) {
              subTrigger = findThinkingSubmenuTrigger();
              if (subTrigger) break;
              await sleep(90);
            }
            if (subTrigger) {
              clickApproveElement(subTrigger);
              await sleep(160);
              picked = await waitForMenuOption(parsedTarget.levelAliases, 1500);
            }
          }
        }
        if (!picked) {
          await closeOpenOverlaysEscape(picker);
          await sleep(80);
          if (!force) {
            if (passiveNotFoundKey === notFoundKey) {
              passiveNotFoundCount += 1;
            } else {
              passiveNotFoundKey = notFoundKey;
              passiveNotFoundCount = 1;
            }
          }
          return { ok: false, status: 'option_not_found' };
        }
        if (picked.getAttribute('aria-checked') === 'true' || picked.classList.contains('selected')) {
          await closeOpenOverlaysEscape(picker);
          resetPassiveNotFoundBackoff();
          return { ok: true, status: 'already_locked' };
        }
        clickApproveElement(picked);
        await sleep(280);
        const afterPicker = findModelPickerButton() || picker;
        const afterLabel = `${getCleanButtonText(afterPicker)} ${afterPicker.getAttribute('aria-label') || ''}`.trim();
        const switched = matchesModelName(afterLabel, modelLockTarget);
        if (switched) {
          await closeOpenOverlaysEscape(afterPicker);
          resetPassiveNotFoundBackoff();
          modelLockSwitchCount += 1;
          updateModelLockBtn(`锁模型：已切回${modelLockTarget}`);
          if (modelLockFeedbackTimer !== null) clearTimeout(modelLockFeedbackTimer);
          modelLockFeedbackTimer = setTimeout(() => {
            modelLockFeedbackTimer = null;
            updateModelLockBtn();
          }, 1800);
          return { ok: true, status: 'switched' };
        }
        await closeOpenOverlaysEscape(picker);
        await sleep(80);
        if (!force) {
          if (passiveNotFoundKey === notFoundKey) {
            passiveNotFoundCount += 1;
          } else {
            passiveNotFoundKey = notFoundKey;
            passiveNotFoundCount = 1;
          }
        }
        return { ok: false, status: 'verify_failed' };
      } catch (err) {
        console.error('[web-ai-local-mcp model-lock]', err);
        await closeOpenOverlaysEscape(picker);
        return { ok: false, status: 'error' };
      } finally {
        if (inFlightModelLockPromise === run) {
          inFlightModelLockPromise = null;
        }
      }
    })();

    inFlightModelLockPromise = run;
    return run;
  }

  async function triggerAutoResume() {
    const composer = findComposer();
    if (!composer) return { ok: false, reason: 'no_composer' };
    if (getComposerText(composer).length > 0) {
      return { ok: false, reason: 'draft_present' };
    }

    const lockRes = await ensureLockedModel({ force: true });
    if (modelLockEnabled && lockRes && !lockRes.ok) {
      showModelLockBlockedWarning(lockRes.status);
      return { ok: false, reason: 'model_lock_blocked', status: lockRes.status };
    }
    clearComposer(composer);
    await sleep(120);

    // 先输入 @Web AI Local MCP 触发官方连接器联想菜单
    insertTextIntoComposer(composer, `@${CONFIG.appMentionName}`);

    let pickedMention = false;
    const mentionWaitMs = document.hidden ? 4500 : 1800;
    const deadline = Date.now() + mentionWaitMs;
    while (Date.now() < deadline) {
      const option = findMentionOption(CONFIG.appMentionName);
      if (option) {
        option.click();
        pickedMention = true;
        break;
      }
      await sleep(120);
    }

    await sleep(pickedMention ? 240 : 160);
    insertTextIntoComposer(composer, ` ${CONFIG.resumeSuffix}`);
    await sleep(260);

    const sendDeadline = Date.now() + (document.hidden ? 2500 : 1200);
    while (Date.now() < sendDeadline) {
      const sendBtn = findSendButton();
      if (sendBtn) {
        sendBtn.click();
        return { ok: true, reason: 'sent' };
      }
      await sleep(120);
    }

    // 兜底模拟 Enter 发送
    composer.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true })
    );
    return { ok: true, reason: 'sent' };
  }

  function isMentionMenuOpen() {
    if (findMentionOption(CONFIG.appMentionName)) return true;
    const composer = findComposer();
    if (!composer) return false;
    const text = getComposerText(composer);
    if (!/(?:^|\s)@[^\s]*$/.test(text)) return false;
    const nodes = document.querySelectorAll(
      '.cdk-overlay-container [role="listbox"], .cdk-overlay-container [role="option"], .cdk-overlay-container .mat-mdc-option'
    );
    for (const n of nodes) {
      if (isVisible(n)) return true;
    }
    return false;
  }

  function hasMentionChip(composer, appName) {
    if (!composer) return false;
    const target = appName.toLowerCase();
    const chipSelectors = [
      '[data-mention]',
      '[data-extension]',
      '.mention',
      'span[contenteditable="false"]',
      'button[aria-label]',
    ];
    for (const sel of chipSelectors) {
      const nodes = composer.querySelectorAll(sel);
      for (const n of nodes) {
        const txt = (n.innerText || n.textContent || n.getAttribute('aria-label') || '').trim().toLowerCase();
        if (txt.includes(target)) return true;
      }
    }
    return false;
  }

  function moveCaretToEnd(composer) {
    composer.focus();
    if (composer.tagName === 'TEXTAREA' || composer.tagName === 'INPUT') {
      const len = (composer.value || '').length;
      composer.setSelectionRange(len, len);
      return;
    }
    const sel = window.getSelection();
    if (!sel) return;
    const target = composer.querySelector('p:last-of-type') || composer;
    const range = document.createRange();
    range.selectNodeContents(target);
    range.collapse(false);
    sel.removeAllRanges();
    sel.addRange(range);
  }

  async function autoAttachMentionAndSend(composer, opts = {}) {
    const shouldAttachMention = !opts || opts.attachMention !== false;
    if (!composer || isAutoMentionSending || isTriggering) return;
    isAutoMentionSending = true;
    if (shouldAttachMention) {
      updateAutoMentionBtn('自动@：挂载中...');
    }
    try {
      if (modelLockEnabled) {
        const lockRes = await ensureLockedModel({ force: true });
        if (lockRes && !lockRes.ok) {
          showModelLockBlockedWarning(lockRes.status);
          return;
        }
      }
      if (shouldAttachMention) {
        moveCaretToEnd(composer);
        const curText = getComposerText(composer);
        const prefix = curText && !/\s$/.test(curText) ? ' ' : '';
        insertTextIntoComposer(composer, `${prefix}@${CONFIG.appMentionName}`);

        let pickedMention = false;
        const deadline = Date.now() + (document.hidden ? 4500 : 1800);
        while (Date.now() < deadline) {
          const option = findMentionOption(CONFIG.appMentionName);
          if (option) {
            option.click();
            pickedMention = true;
            break;
          }
          await sleep(100);
        }

        await sleep(pickedMention ? 220 : 140);
      }

      const sendDeadline = Date.now() + 1200;
      let sent = false;
      while (Date.now() < sendDeadline) {
        const sendBtn = findSendButton();
        if (sendBtn) {
          sendBtn.click();
          sent = true;
          break;
        }
        await sleep(100);
      }

      if (!sent) {
        composer.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true })
        );
      }
      reportCurrentSession({ resetBackoff: true });
    } catch (err) {
      console.error('[web-ai-local-mcp auto-mention]', err);
    } finally {
      isAutoMentionSending = false;
      updateAutoMentionBtn();
    }
  }

  function installAutoMentionInterceptors() {
    if (autoMentionInterceptorsInstalled) return;
    autoMentionInterceptorsInstalled = true;

    document.addEventListener(
      'keydown',
      (ev) => {
        if (!ev.isTrusted) return;
        if (ev.key !== 'Enter' || ev.shiftKey || ev.ctrlKey || ev.metaKey || ev.altKey) return;
        if (ev.isComposing || ev.keyCode === 229) return;
        const composer = findComposer();
        if (!composer || !composer.contains(ev.target)) return;
        if (isAutoMentionSending || isTriggering) {
          ev.preventDefault();
          ev.stopImmediatePropagation();
          return;
        }
        if (isMentionMenuOpen() || isGenerating()) return;
        const hasText = getComposerText(composer).length > 0;
        const canSend = hasText || Boolean(findSendButton());
        if (!canSend) return;
        const needsMention = hasText && autoMentionEnabled && !hasMentionChip(composer, CONFIG.appMentionName);
        const needsModelLock = modelLockEnabled && !isCurrentModelLocked();
        if (!needsMention && !needsModelLock) {
          reportCurrentSession({ resetBackoff: true });
          return;
        }

        ev.preventDefault();
        ev.stopImmediatePropagation();
        autoAttachMentionAndSend(composer, { attachMention: needsMention });
      },
      true
    );

    document.addEventListener(
      'click',
      (ev) => {
        if (!ev.isTrusted) return;
        const btn =
          ev.target && ev.target.closest
            ? ev.target.closest(
                'button.send-button, button[aria-label*="Send" i], button[aria-label*="发送"], button[mattooltip*="Send" i], button[mattooltip*="发送"]'
              )
            : null;
        if (!btn || !isVisible(btn) || btn.disabled || btn.getAttribute('aria-disabled') === 'true') return;
        const composer = findComposer();
        if (!composer || isGenerating()) return;
        if (isAutoMentionSending || isTriggering) {
          ev.preventDefault();
          ev.stopImmediatePropagation();
          return;
        }
        const hasText = getComposerText(composer).length > 0;
        const needsMention = hasText && autoMentionEnabled && !hasMentionChip(composer, CONFIG.appMentionName);
        const needsModelLock = modelLockEnabled && !isCurrentModelLocked();
        if (!needsMention && !needsModelLock) {
          reportCurrentSession({ resetBackoff: true });
          return;
        }

        ev.preventDefault();
        ev.stopImmediatePropagation();
        autoAttachMentionAndSend(composer, { attachMention: needsMention });
      },
      true
    );
  }

  const APPROVE_ALWAYS_LABELS = new Set([
    '始终允许',
    '总是允许',
    '一律允许',
    '一律允許',
    '始終允許',
    '總是允許',
    'always allow',
  ]);
  const APPROVE_ONCE_LABELS = new Set([
    '允许一次',
    '仅允许一次',
    '本次允许',
    '允許一次',
    '僅允許一次',
    'allow once',
    'allow this time',
  ]);
  const APPROVE_PLAIN_LABELS = new Set(['允许', '允許', 'allow']);
  const APPROVE_ALWAYS_RE =
    /^(?:始终|总是|一律|永久|在此对话中(?:始终|总是)?|对此工具(?:始终|总是)?|为本次对话(?:始终|总是)?)(?:允许|同意)/;
  const APPROVE_ALWAYS_EN_RE = /^always\s+allow\b/i;
  const APPROVE_ONCE_RE =
    /^(?:仅?允许(?:一次|本次|此次|此工具|当前操作)|本次允许|仅限此(?:次|对话)允许)/;
  const APPROVE_ONCE_EN_RE =
    /^allow\s+(?:once|this\s+time|for\s+this\s+chat|in\s+this\s+chat|this\s+tool)\b/i;
  const APPROVE_PLAIN_RE = /^(?:允许|同意)(?:使用|运行|执行|调用|访问|继续)?$/;
  const APPROVE_PLAIN_EN_RE = /^allow(?:\s+(?:use|tool|access|action))?$/i;
  const APPROVE_NEGATIVE_LABEL_RE =
    /(?:不允许|不允許|拒绝|拒絕|取消|don'?t\s+allow|do\s+not\s+allow|disallow|deny|reject|cancel)/i;
  const REJECT_SIBLING_LABELS = new Set([
    '拒绝',
    '拒絕',
    '不允许',
    '不允許',
    '暂不允许',
    '暫不允許',
    '跳过',
    '跳過',
    '停止',
    '否',
    '取消',
    '拒絶',
    'cancel',
    'deny',
    'decline',
    "don't allow",
    'do not allow',
    'reject',
    'skip',
    'dismiss',
    'not now',
    'stop',
  ]);
  const REJECT_SIBLING_ZH_RE = /^(?:拒绝|拒絕|不允许|不允許|暂不允许|暫不允許|取消|跳过|跳過)/;
  const REJECT_SIBLING_EN_RE =
    /^(?:cancel|deny|decline|reject|don'?t\s+allow|do\s+not\s+allow|skip|dismiss|not\s+now)\b/i;
  const APPROVE_HARD_FORBIDDEN_RE =
    /(?:删除对话|删除此对话|delete\s+chat|断开连接|移除连接|disconnect|remove\s+app|退出登录|sign\s+out)/i;
  const APPROVE_BROWSER_PERM_RE =
    /(?:cookie|通知权限|桌面通知|browser\s+notifications?|剪贴板|clipboard|摄像头|camera|麦克风|microphone|位置信息|获取位置|geolocation)/i;
  const APPROVE_STRONG_MCP_RE =
    /(?:web\s*ai\s*local\s*mcp|web-ai-local-mcp|local\s*mcp|\bmcp\b|工具调用|调用工具|扩展程序|关联应用|connected\s+app|search_files|list_files|batch_read|get_pending_task|report_task_done|work_gate|save_project_memory|run_command|edit_file|write_file|read_file|tool\s+call)/i;
  const APPROVE_POSITIVE_CONTEXT_RE =
    /(?:web\s*ai\s*local\s*mcp|web-ai-local-mcp|local\s*mcp|\bmcp\b|工具|tool|扩展|extension|关联应用|connected\s+app|是否允许|请求使用|请求权限|需要您的许可|需要许可|想要使用|运行|执行|调用|访问|wants?\s+to\s+(?:use|run|call|access)|allow\s+.+\s+to|confirm\s+action|permission)/i;
  const ICON_CLASS_RE =
    /(?:^|\s)(?:mat-icon|material-icons|material-symbols|google-symbols|google-material-icons)/;

  function getCleanButtonText(btn) {
    if (!btn) return '';
    let raw = '';
    if (btn.childNodes && btn.childNodes.length > 0) {
      const parts = [];
      const walk = (node) => {
        if (!node) return;
        if (node.nodeType === 3) {
          parts.push(node.nodeValue || '');
          return;
        }
        if (node.nodeType !== 1) return;
        const el = node;
        const tag = (el.tagName || '').toUpperCase();
        const cls = typeof el.className === 'string' ? el.className : '';
        if (
          el.getAttribute('aria-hidden') === 'true' ||
          el.getAttribute('role') === 'img' ||
          tag === 'MAT-ICON' ||
          tag === 'SVG' ||
          tag === 'STYLE' ||
          tag === 'SCRIPT' ||
          (cls && ICON_CLASS_RE.test(cls))
        ) {
          return;
        }
        for (const child of el.childNodes) walk(child);
      };
      walk(btn);
      raw = parts.join(' ');
    }
    if (!raw.trim()) {
      raw = btn.innerText || btn.textContent || btn.getAttribute('aria-label') || '';
    }
    return raw.replace(/\s+/g, ' ').trim();
  }

  function classifyApproveLabel(label) {
    const norm = String(label || '').replace(/\s+/g, ' ').trim().toLowerCase();
    if (!norm || APPROVE_NEGATIVE_LABEL_RE.test(norm)) return 0;
    const compact = /[\u4e00-\u9fff]/.test(norm) ? norm.replace(/\s+/g, '') : norm;
    if (
      APPROVE_ALWAYS_LABELS.has(norm) ||
      APPROVE_ALWAYS_LABELS.has(compact) ||
      APPROVE_ALWAYS_RE.test(compact) ||
      APPROVE_ALWAYS_EN_RE.test(norm)
    ) {
      return 1;
    }
    if (
      APPROVE_ONCE_LABELS.has(norm) ||
      APPROVE_ONCE_LABELS.has(compact) ||
      APPROVE_ONCE_RE.test(compact) ||
      APPROVE_ONCE_EN_RE.test(norm)
    ) {
      return 2;
    }
    if (
      APPROVE_PLAIN_LABELS.has(norm) ||
      APPROVE_PLAIN_LABELS.has(compact) ||
      APPROVE_PLAIN_RE.test(compact) ||
      APPROVE_PLAIN_EN_RE.test(norm)
    ) {
      return 3;
    }
    return 0;
  }

  function isRejectSiblingLabel(label) {
    const norm = String(label || '').replace(/\s+/g, ' ').trim().toLowerCase();
    if (!norm) return false;
    const compact = /[\u4e00-\u9fff]/.test(norm) ? norm.replace(/\s+/g, '') : norm;
    return (
      REJECT_SIBLING_LABELS.has(norm) ||
      REJECT_SIBLING_LABELS.has(compact) ||
      REJECT_SIBLING_ZH_RE.test(compact) ||
      REJECT_SIBLING_EN_RE.test(norm)
    );
  }

  function collectVisibleButtons(root, out, controlBar, seen = new Set()) {
    if (!root || seen.has(root)) return;
    seen.add(root);
    if (controlBar && root === controlBar) return;
    if (root.nodeType === 1) {
      const tag = (root.tagName || '').toUpperCase();
      const role = root.getAttribute ? root.getAttribute('role') : null;
      if (
        (tag === 'BUTTON' || role === 'button') &&
        isVisible(root) &&
        !root.disabled &&
        root.getAttribute('aria-disabled') !== 'true'
      ) {
        out.push(root);
      }
      if (root.shadowRoot) {
        collectVisibleButtons(root.shadowRoot, out, controlBar, seen);
      }
    }
    const children = root.children;
    if (!children || !children.length) return;
    for (let i = 0; i < children.length; i += 1) {
      collectVisibleButtons(children[i], out, controlBar, seen);
    }
  }

  function parentOrShadowHost(node) {
    if (!node) return null;
    if (node.parentElement) return node.parentElement;
    if (node.parentNode && node.parentNode.nodeType === 11 && node.parentNode.host) {
      return node.parentNode.host;
    }
    return null;
  }

  function findPermissionContainer(btn) {
    if (!btn) return null;
    const modalSel =
      'mat-dialog-container, dialog, [role="dialog"], [role="alertdialog"], .cdk-overlay-pane, [class*="confirmation" i], [class*="permission" i]';
    const stopSel = 'model-response, [data-message-author-role="model"], .response-container, main, chat-window';

    // 1. 模态弹窗/浮层/权限卡片优先直接作为容器
    let modalCur = btn;
    while (modalCur) {
      if (modalCur.matches && modalCur.matches(modalSel)) return modalCur;
      modalCur = parentOrShadowHost(modalCur);
    }

    // 2. 内联卡片：向上寻找最小完整确认卡片（含批准与拒绝兄弟按钮、或含正向权限语境），兼容 Shadow DOM
    let cur = parentOrShadowHost(btn);
    let fallbackCard = null;
    for (let depth = 0; cur && depth < 10; depth += 1) {
      if (cur === document.body || cur === document.documentElement) break;
      if (cur.matches && cur.matches(stopSel)) break;
      const visibleBtns = [];
      collectVisibleButtons(cur, visibleBtns, null);
      if (visibleBtns.length >= 2 && visibleBtns.length <= 10) {
        const text = String(cur.innerText || cur.textContent || '').trim();
        if (text.length >= 4 && text.length <= 4000) {
          const hasReject = visibleBtns.some((b) => {
            const label = getCleanButtonText(b) || String(b.getAttribute('aria-label') || '');
            return isRejectSiblingLabel(label);
          });
          if (hasReject) return cur;
          if (!fallbackCard && APPROVE_POSITIVE_CONTEXT_RE.test(text)) {
            fallbackCard = cur;
          }
        }
      }
      cur = parentOrShadowHost(cur);
    }
    if (fallbackCard) return fallbackCard;

    // 3. 兜底回退到最近的回复容器或直接父节点
    return (btn.closest && btn.closest('model-response, [data-message-author-role="model"], .response-container')) || parentOrShadowHost(btn);
  }

  function clickApproveElement(el) {
    try {
      if (typeof el.focus === 'function') el.focus({ preventScroll: true });
    } catch (_) {}
    if (typeof PointerEvent === 'function') {
      for (const type of ['pointerdown', 'pointerup']) {
        try {
          el.dispatchEvent(new PointerEvent(type, { bubbles: true, cancelable: true, view: window, isPrimary: true }));
        } catch (_) {}
      }
    }
    for (const type of ['mousedown', 'mouseup']) {
      try {
        el.dispatchEvent(new MouseEvent(type, { bubbles: true, cancelable: true, view: window }));
      } catch (_) {}
    }
    if (typeof el.click === 'function') el.click();
  }

  function tryAutoApprovePermission() {
    if (!autoApproveEnabled) return false;
    const now = Date.now();
    const elapsed = now - lastAutoApproveAt;
    if (elapsed < CONFIG.autoApproveCooldownMs) {
      if (approveCooldownTimer === null) {
        approveCooldownTimer = setTimeout(() => {
          approveCooldownTimer = null;
          tryAutoApprovePermission();
        }, CONFIG.autoApproveCooldownMs - elapsed + 30);
      }
      return false;
    }

    const controlBar = document.getElementById('web-ai-local-mcp-control-bar');
    const candidates = [];
    collectVisibleButtons(document.body || document.documentElement, candidates, controlBar);

    const byContainer = new Map();
    for (const btn of candidates) {
      if (!btn) continue;
      const lastClicked = clickedApproveButtons.get(btn);
      if (lastClicked && now - lastClicked < CONFIG.autoApproveButtonRetryMs) continue;
      if (controlBar && controlBar.contains && controlBar.contains(btn)) continue;
      let label = getCleanButtonText(btn);
      let priority = classifyApproveLabel(label);
      if (priority === 0) {
        const aria = String(btn.getAttribute('aria-label') || '').trim();
        const ariaPriority = classifyApproveLabel(aria);
        if (ariaPriority > 0) {
          label = aria;
          priority = ariaPriority;
        }
      }
      if (priority === 0) continue;
      const container = findPermissionContainer(btn);
      if (!container) continue;
      let group = byContainer.get(container);
      if (!group) {
        group = [];
        byContainer.set(container, group);
      }
      group.push({ btn, label, priority });
    }

    for (const [container, items] of byContainer.entries()) {
      // 取尾部 2400 字符，确保长回复底部的确认卡片文案不会被头部截断
      const containerText = String(container.innerText || container.textContent || '')
        .replace(/\s+/g, ' ')
        .trim()
        .slice(-2400);
      if (!containerText || APPROVE_HARD_FORBIDDEN_RE.test(containerText)) continue;

      const allBtns = [];
      collectVisibleButtons(container, allBtns, controlBar);
      const hasRejectSibling = allBtns.some((b) => {
        const label = getCleanButtonText(b) || String(b.getAttribute('aria-label') || '');
        return isRejectSiblingLabel(label);
      });
      const hasStrongMcpContext = APPROVE_STRONG_MCP_RE.test(containerText);
      if (!hasStrongMcpContext && APPROVE_BROWSER_PERM_RE.test(containerText)) continue;
      const hasPositiveContext = hasStrongMcpContext || APPROVE_POSITIVE_CONTEXT_RE.test(containerText);

      // 按优先级排序：始终允许(1) > 允许一次(2) > 允许(3)
      items.sort((a, b) => a.priority - b.priority);
      const best = items[0];

      // 安全护栏：
      // - 「始终允许」需具备强 MCP/工具特征，或同时满足正向权限上下文与拒绝/取消兄弟按钮
      // - 「允许一次」/「允许」必须同时满足存在拒绝/取消按钮 且 具备正向权限上下文，严防误点无关按钮
      const allowed =
        best.priority === 1
          ? hasStrongMcpContext || (hasPositiveContext && hasRejectSibling)
          : hasPositiveContext && hasRejectSibling;
      if (!allowed) continue;

      clickedApproveButtons.set(best.btn, now);
      try {
        clickApproveElement(best.btn);
      } catch (err) {
        console.error('[web-ai-local-mcp auto-approve]', err);
        continue;
      }
      lastAutoApproveAt = Date.now();
      autoApproveCount += 1;
      updateAutoApproveBtn(`自动允许：已点${best.label}`);
      if (autoApproveFeedbackTimer !== null) clearTimeout(autoApproveFeedbackTimer);
      autoApproveFeedbackTimer = setTimeout(() => {
        autoApproveFeedbackTimer = null;
        updateAutoApproveBtn();
      }, 1800);
      reportCurrentSession({ resetBackoff: true });
      return true;
    }
    return false;
  }

  function createStatusPill() {
    const barId = 'web-ai-local-mcp-control-bar';
    if (document.getElementById(barId)) return;

    const bar = document.createElement('div');
    bar.id = barId;
    bar.style.cssText = [
      'position:fixed',
      'right:18px',
      'bottom:18px',
      'z-index:2147483640',
      'display:flex',
      'align-items:center',
      'gap:6px',
      'font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif',
    ].join(';');

    const baseBtnCss = [
      'padding:7px 11px',
      'border-radius:999px',
      'border:1px solid rgba(148,163,184,0.38)',
      'background:rgba(15,23,42,0.88)',
      'color:#f8fafc',
      'font-size:12px',
      'cursor:pointer',
      'box-shadow:0 4px 14px rgba(0,0,0,0.28)',
      'backdrop-filter:blur(8px)',
      'transition:opacity 0.15s ease,border-color 0.15s ease',
    ].join(';');

    const mentionBtn = document.createElement('button');
    mentionBtn.id = 'web-ai-local-mcp-auto-mention-btn';
    mentionBtn.type = 'button';
    mentionBtn.tabIndex = -1;
    mentionBtn.style.cssText = baseBtnCss;
    mentionBtn.title = '开启后，发送普通消息时自动在末尾附带 @Web AI Local MCP 蓝标';
    mentionBtn.addEventListener('mousedown', (ev) => {
      // 防止点击悬浮胶囊抢走输入框焦点，避免随后按 Enter 误触发按钮把开关切回灰色
      ev.preventDefault();
    });
    mentionBtn.addEventListener('click', () => {
      autoMentionEnabled = !autoMentionEnabled;
      localStorage.setItem(CONFIG.autoMentionStorageKey, String(autoMentionEnabled));
      updateAutoMentionBtn();
      mentionBtn.blur();
    });

    const pill = document.createElement('button');
    pill.id = 'web-ai-local-mcp-resume-pill';
    pill.type = 'button';
    pill.tabIndex = -1;
    pill.style.cssText = baseBtnCss;
    pill.title = '点击切换 MCP 自动续接开关；按住 Shift 点击清零计数';
    pill.addEventListener('mousedown', (ev) => {
      ev.preventDefault();
    });
    pill.addEventListener('click', (ev) => {
      if (ev.shiftKey) {
        consecutiveCount = 0;
        updatePill();
        pill.blur();
        return;
      }
      enabled = !enabled;
      localStorage.setItem(CONFIG.storageKey, String(enabled));
      if (enabled) consecutiveCount = 0;
      updatePill();
      pill.blur();
    });

    const approveBtn = document.createElement('button');
    approveBtn.id = 'web-ai-local-mcp-auto-approve-btn';
    approveBtn.type = 'button';
    approveBtn.tabIndex = -1;
    approveBtn.style.cssText = baseBtnCss;
    approveBtn.title =
      '开启后，自动点击 MCP 工具调用权限确认（优先「始终允许」，无则回退「允许一次」/「允许」）；Shift+点击清零计数';
    approveBtn.addEventListener('mousedown', (ev) => {
      ev.preventDefault();
    });
    approveBtn.addEventListener('click', (ev) => {
      if (ev.shiftKey) {
        autoApproveCount = 0;
        updateAutoApproveBtn();
        approveBtn.blur();
        return;
      }
      autoApproveEnabled = !autoApproveEnabled;
      localStorage.setItem(CONFIG.autoApproveStorageKey, String(autoApproveEnabled));
      updateAutoApproveBtn();
      approveBtn.blur();
    });

    const modelLockBtn = document.createElement('button');
    modelLockBtn.id = 'web-ai-local-mcp-model-lock-btn';
    modelLockBtn.type = 'button';
    modelLockBtn.tabIndex = -1;
    modelLockBtn.style.cssText = baseBtnCss;
    modelLockBtn.title = '开启后，发送前及空闲时自动锁定目标模型（默认 Neon 高）；Shift+点击可修改目标模型名';
    modelLockBtn.addEventListener('mousedown', (ev) => {
      ev.preventDefault();
    });
    modelLockBtn.addEventListener('click', (ev) => {
      if (ev.shiftKey) {
        const curPicker = findModelPickerButton();
        const curName = curPicker ? getCleanButtonText(curPicker) : '';
        const hint = curName ? `（当前页面模型：${curName}）` : '';
        const nextName = window.prompt(`请输入要锁定的 Gemini 模型名称${hint}：`, modelLockTarget);
        if (nextName !== null && nextName.trim()) {
          modelLockTarget = nextName.trim().slice(0, 32);
          localStorage.setItem(CONFIG.modelLockTargetStorageKey, modelLockTarget);
          modelLockEnabled = true;
          localStorage.setItem(CONFIG.modelLockStorageKey, 'true');
          resetPassiveNotFoundBackoff();
          updateModelLockBtn();
          reportCurrentSession();
          ensureLockedModel({ force: true });
        }
        modelLockBtn.blur();
        return;
      }
      modelLockEnabled = !modelLockEnabled;
      localStorage.setItem(CONFIG.modelLockStorageKey, String(modelLockEnabled));
      resetPassiveNotFoundBackoff();
      updateModelLockBtn();
      reportCurrentSession();
      if (modelLockEnabled) ensureLockedModel({ force: true });
      modelLockBtn.blur();
    });

    bar.appendChild(modelLockBtn);
    bar.appendChild(approveBtn);
    bar.appendChild(mentionBtn);
    bar.appendChild(pill);
    document.body.appendChild(bar);
    updateModelLockBtn();
    updateAutoApproveBtn();
    updateAutoMentionBtn();
    updatePill();
  }

  function updateModelLockBtn(extra = '', isWarning = false) {
    const btn = document.getElementById('web-ai-local-mcp-model-lock-btn');
    if (!btn) return;
    if (extra) {
      btn.textContent = extra;
      btn.style.opacity = '0.98';
      btn.style.borderColor = isWarning ? 'rgba(248,113,113,0.92)' : 'rgba(167,139,250,0.88)';
      return;
    }
    if (modelLockEnabled) {
      const suffix = modelLockSwitchCount > 0 ? ` (${modelLockSwitchCount})` : '';
      btn.textContent = `锁模型：${modelLockTarget}${suffix}`;
      btn.style.opacity = '0.96';
      btn.style.borderColor = 'rgba(167,139,250,0.78)';
    } else {
      btn.textContent = '锁模型：关';
      btn.style.opacity = '0.62';
      btn.style.borderColor = 'rgba(148,163,184,0.38)';
    }
  }

  function updateAutoApproveBtn(extra = '') {
    const btn = document.getElementById('web-ai-local-mcp-auto-approve-btn');
    if (!btn) return;
    if (extra) {
      btn.textContent = extra;
      btn.style.opacity = '0.96';
      btn.style.borderColor = 'rgba(52,211,153,0.85)';
      return;
    }
    if (autoApproveEnabled) {
      btn.textContent = `自动允许：开 (${autoApproveCount})`;
      btn.style.opacity = '0.96';
      btn.style.borderColor = 'rgba(52,211,153,0.75)';
    } else {
      btn.textContent = `自动允许：关 (${autoApproveCount})`;
      btn.style.opacity = '0.62';
      btn.style.borderColor = 'rgba(148,163,184,0.38)';
    }
  }

  function updateAutoMentionBtn(extra = '') {
    const btn = document.getElementById('web-ai-local-mcp-auto-mention-btn');
    if (!btn) return;
    if (extra) {
      btn.textContent = extra;
      btn.style.opacity = '0.96';
      btn.style.borderColor = 'rgba(96,165,250,0.75)';
      return;
    }
    if (autoMentionEnabled) {
      btn.textContent = '自动@：开';
      btn.style.opacity = '0.96';
      btn.style.borderColor = 'rgba(96,165,250,0.75)';
    } else {
      btn.textContent = '自动@：关';
      btn.style.opacity = '0.62';
      btn.style.borderColor = 'rgba(148,163,184,0.38)';
    }
  }

  function updatePill(extra = '') {
    const pill = document.getElementById('web-ai-local-mcp-resume-pill');
    if (!pill) return;
    if (!enabled) {
      pill.textContent = `MCP 续接：已暂停 (${consecutiveCount})`;
      pill.style.opacity = '0.62';
      return;
    }
    pill.style.opacity = '0.96';
    if (extra) {
      pill.textContent = `MCP 续接：${extra}`;
      return;
    }
    if (consecutiveCount >= CONFIG.maxConsecutive) {
      pill.textContent = `MCP 续接：已达上限 (${consecutiveCount})`;
      return;
    }
    pill.textContent = `MCP 续接：监听中 (${consecutiveCount})`;
  }

  async function pollLoop() {
    createStatusPill();
    // 优先检测并自动点击 MCP 工具调用权限确认弹窗（即使正在生成中或已暂停自动续接也可独立工作）
    tryAutoApprovePermission();
    if (location.pathname !== lastPathname) {
      lastPathname = location.pathname;
      consecutiveCount = 0;
      pendingStableFingerprint = '';
      pendingStableTicks = 0;
      blockedModelLockKey = '';
      const switchedResp = getLatestModelResponse();
      if (switchedResp && switchedResp.text) {
        awaitingPostSwitchSnapshot = false;
        if (hasStandaloneSentinel(switchedResp.text)) {
          lastHandledFingerprint = `${location.pathname}::${switchedResp.count}::${switchedResp.text.slice(-260)}`;
        } else {
          lastHandledFingerprint = '';
        }
      } else {
        // 新会话历史消息尚未渲染完成，等待首条可见消息落定后再标记为已读，防止误触发旧暗号
        awaitingPostSwitchSnapshot = true;
        lastHandledFingerprint = '';
      }
      updatePill();
      reportCurrentSession();
      return;
    }
    if (awaitingPostSwitchSnapshot) {
      const switchedResp = getLatestModelResponse();
      if (!switchedResp || !switchedResp.text) return;
      awaitingPostSwitchSnapshot = false;
      if (hasStandaloneSentinel(switchedResp.text)) {
        lastHandledFingerprint = `${location.pathname}::${switchedResp.count}::${switchedResp.text.slice(-260)}`;
      }
      return;
    }
    if (!enabled || isTriggering || isAutoMentionSending) return;
    if (consecutiveCount >= CONFIG.maxConsecutive) {
      updatePill();
      return;
    }
    if (Date.now() - lastTriggerAt < CONFIG.cooldownMs) return;
    const generatingNow = isGenerating();
    if (generatingNow) {
      if (!wasGenerating) {
        wasGenerating = true;
        reportCurrentSession({ resetBackoff: true });
      }
      pendingStableFingerprint = '';
      pendingStableTicks = 0;
      return;
    }
    wasGenerating = false;

    if (modelLockEnabled && !document.hidden && !isMentionMenuOpen() && !inFlightModelLockPromise) {
      ensureLockedModel({ force: false });
    }

    const latest = getLatestModelResponse();
    if (!latest || !latest.text) return;

    // 仅当末尾 3 行包含独立 [NEED_MCP_RESUME] 或兼容旧会话显式续接提示时触发
    if (!hasStandaloneSentinel(latest.text)) {
      pendingStableFingerprint = '';
      pendingStableTicks = 0;
      return;
    }

    const tail = latest.text.slice(-260);
    const fingerprint = `${location.pathname}::${latest.count}::${tail}`;
    if (fingerprint === lastHandledFingerprint) return;
    const lockBlockKey = `${fingerprint}::${modelLockTarget.toLowerCase()}`;
    if (modelLockEnabled && blockedModelLockKey === lockBlockKey) return;

    // 连续两次检查均未在生成中且末尾指纹一致，避免流式间隙提前触发
    if (fingerprint !== pendingStableFingerprint) {
      pendingStableFingerprint = fingerprint;
      pendingStableTicks = 1;
      return;
    }
    pendingStableTicks += 1;
    if (pendingStableTicks < 2) return;

    isTriggering = true;
    pendingStableFingerprint = '';
    pendingStableTicks = 0;
    updatePill(document.hidden ? '后台移交无头续接...' : '正在续接...');
    try {
      // 当标签页处于后台时，Chrome 会冻结焦点与 Angular 浮层渲染；
      // 优先通知本机 MCP 无头 Chrome 守护进程代发 @Web AI Local MCP 继续，不抢占桌面焦点。
      if (document.hidden) {
        const remote = await localBridgePost(
          '/activity/watcher/trigger',
          {
            url: location.href,
            title: document.title || '',
            account_email: detectCurrentGoogleEmail(),
            fingerprint,
            lock_model: modelLockEnabled ? modelLockTarget : '',
          },
          50000
        );
        if (remote && remote.ok) {
          lastHandledFingerprint = fingerprint;
          consecutiveCount += 1;
          lastTriggerAt = Date.now();
          updatePill(`无头已续接 (${consecutiveCount})`);
          return;
        }
        if (remote && remote.reason === 'model_lock_blocked') {
          blockedModelLockKey = lockBlockKey;
          showModelLockBlockedWarning(remote.status || 'headless_blocked');
          lastTriggerAt = Date.now();
          updatePill(`已拦截·非${modelLockTarget}`);
          return;
        }
        if (remote && (remote.reason === 'in_progress' || remote.reason === 'timeout' || remote.reason === 'cooldown')) {
          // 无头端已在处理或冷却中，避免回退到页面内造成双重发送
          updatePill(remote.reason === 'timeout' ? '无头处理超时' : '无头处理中...');
          return;
        }
        // 若无头守护未开启或本机桥不可达，回退到页面内发送逻辑（或等切回前台自动重试）
      }

      const outcome = await triggerAutoResume();
      if (outcome.ok) {
        lastHandledFingerprint = fingerprint;
        consecutiveCount += 1;
        lastTriggerAt = Date.now();
        updatePill(`已续接 (${consecutiveCount})`);
      } else if (outcome.reason === 'model_lock_blocked') {
        blockedModelLockKey = lockBlockKey;
        lastTriggerAt = Date.now();
        updatePill(`已拦截·非${modelLockTarget}`);
      } else if (outcome.reason === 'draft_present') {
        // 前台输入框已有用户草稿时，不覆盖草稿，改为移交无头 Chrome 独立配置代发续接
        updatePill('保留草稿 · 移交无头续接...');
        const remote = await localBridgePost(
          '/activity/watcher/trigger',
          {
            url: location.href,
            title: document.title || '',
            account_email: detectCurrentGoogleEmail(),
            fingerprint,
            lock_model: modelLockEnabled ? modelLockTarget : '',
          },
          50000
        );
        if (remote && remote.ok) {
          lastHandledFingerprint = fingerprint;
          consecutiveCount += 1;
          lastTriggerAt = Date.now();
          updatePill(`无头已续接 · 草稿已保留 (${consecutiveCount})`);
        } else if (remote && remote.reason === 'model_lock_blocked') {
          blockedModelLockKey = lockBlockKey;
          showModelLockBlockedWarning(remote.status || 'headless_blocked');
          lastTriggerAt = Date.now();
          updatePill(`已拦截·非${modelLockTarget}`);
        } else if (remote && (remote.reason === 'in_progress' || remote.reason === 'cooldown')) {
          updatePill('无头处理中 · 草稿已保留');
        } else {
          lastHandledFingerprint = fingerprint;
          updatePill('有草稿已跳过');
        }
      } else {
        updatePill('未找到输入框');
      }
    } catch (err) {
      console.error('[web-ai-local-mcp auto-resume]', err);
      updatePill('触发失败');
    } finally {
      isTriggering = false;
      setTimeout(() => updatePill(), 2500);
    }
  }

  function scheduleApproveCheck() {
    if (!autoApproveEnabled || approveMutationTimer !== null) return;
    approveMutationTimer = setTimeout(() => {
      approveMutationTimer = null;
      tryAutoApprovePermission();
    }, 220);
  }

  function scheduleMutationCheck() {
    if (mutationTimer !== null) return;
    mutationTimer = setTimeout(() => {
      mutationTimer = null;
      pollLoop();
    }, 900);
  }

  function startBackgroundHeartbeat() {
    setInterval(pollLoop, CONFIG.pollIntervalMs);
    try {
      const workerCode = `setInterval(() => postMessage('tick'), ${CONFIG.pollIntervalMs});`;
      const blob = new Blob([workerCode], { type: 'application/javascript' });
      const worker = new Worker(URL.createObjectURL(blob));
      worker.onmessage = () => {
        if (autoApproveEnabled) tryAutoApprovePermission();
        if (enabled && !isTriggering && !isAutoMentionSending) pollLoop();
      };
    } catch (_) {
      // 若页面 CSP 禁止 Blob Worker，则自动退回主线程 setInterval + MutationObserver
    }
  }

  // 启动时先把当前页面已有的最新一条标记为已读，避免刷新页面时误触发旧暗号
  setTimeout(() => {
    const initResp = getLatestModelResponse();
    if (initResp && hasStandaloneSentinel(initResp.text)) {
      lastHandledFingerprint = `${location.pathname}::${initResp.count}::${initResp.text.slice(-260)}`;
    }
    createStatusPill();
    installAutoMentionInterceptors();
    startBackgroundHeartbeat();
    reportCurrentSession();
    setInterval(() => reportCurrentSession(), 60000);
    if (document.body) {
      const observer = new MutationObserver(() => {
        if (autoApproveEnabled) scheduleApproveCheck();
        if (enabled && !isTriggering && !isAutoMentionSending) scheduleMutationCheck();
      });
      observer.observe(document.body, { childList: true, subtree: true, characterData: true });
    }
    document.addEventListener('visibilitychange', () => {
      if (autoApproveEnabled) scheduleApproveCheck();
      if (enabled && !isTriggering && !isAutoMentionSending) scheduleMutationCheck();
    });
    window.addEventListener('storage', (ev) => {
      if (ev.key === CONFIG.autoApproveStorageKey) {
        autoApproveEnabled = ev.newValue !== 'false';
        updateAutoApproveBtn();
      } else if (ev.key === CONFIG.autoMentionStorageKey) {
        autoMentionEnabled = ev.newValue !== 'false';
        updateAutoMentionBtn();
      } else if (ev.key === CONFIG.modelLockStorageKey) {
        modelLockEnabled = ev.newValue !== 'false';
        resetPassiveNotFoundBackoff();
        updateModelLockBtn();
        reportCurrentSession();
      } else if (ev.key === CONFIG.modelLockTargetStorageKey) {
        modelLockTarget = (ev.newValue || CONFIG.defaultModelLockTarget).trim() || CONFIG.defaultModelLockTarget;
        resetPassiveNotFoundBackoff();
        updateModelLockBtn();
        reportCurrentSession();
      } else if (ev.key === CONFIG.storageKey) {
        enabled = ev.newValue !== 'false';
        updatePill();
      }
    });
  }, 1500);
})();
