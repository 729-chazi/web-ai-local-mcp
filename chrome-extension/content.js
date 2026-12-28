/**
 * Content script for Web AI Local MCP — Gemini Helper (MV3).
 *
 * Responsibilities:
 * 1. Foreground: debounced MutationObserver auto-clicks visible MCP tool approval
 *    buttons inside verified MCP/tool-approval dialogs (fail-closed until settings load,
 *    auto-disconnects if extension context is invalidated).
 * 2. Background-driven: responds to `MCP_INSPECT` and `MCP_SUBMIT_RESUME` messages
 *    from `background.js` so `chrome.alarms` can inspect, approve, and resume even
 *    when this tab is hidden or occluded.
 */

(() => {
  if (window.__MCP_MV3_HELPER_LOADED__) return;
  window.__MCP_MV3_HELPER_LOADED__ = true;

  const APPROVE_BTN_RE = /^(Allow|Approve|Continue|Confirm|Run|允许|同意|继续|确认|运行)$/i;
  const STOP_BTN_RE = /(stop|cancel|停止|中止)/i;
  const SEND_BTN_RE = /(send|submit|发送|提交)/i;
  const TOOL_APPROVAL_CONTEXT_RE = /(web ai local mcp|\bmcp\b|tool call|run tool|allow .* to access|允许.*工具|调用.*工具|外部工具|扩展程序)/i;
  const DANGEROUS_DIALOG_RE = /(delete chat|delete conversation|permanently delete|delete gem|删除对话|永久删除|注销|取消订阅|delete account)/i;
  const SENTINEL_TRAILING_LINE_RE = /(?:^|\n)\s*\[NEED_MCP_RESUME\]\s*$/;
  const DIALOG_SEL = '[data-testid="tool-approval"], [role="dialog"], mat-dialog-container, [aria-modal="true"]';
  const MODEL_TURN_SEL = 'model-response, [data-turn-role="model"], [data-testid="model-response"], .model-response-text';

  // Fail-closed until chrome.storage.local resolves user settings
  let settingsLoaded = false;
  let cachedSettings = {
    enabled: false,
    autoApprove: false,
    autoResume: false,
    autoMention: false,
    mentionName: 'Web AI Local MCP',
    resumeText: '继续',
  };
  let lastAutoApproveAt = 0;
  let isAutoMentionSending = false;

  const RUNNING_IN_EXTENSION = typeof chrome !== 'undefined' && Boolean(chrome.runtime && chrome.runtime.id);

  function isExtensionAlive() {
    if (!RUNNING_IN_EXTENSION) return true; // Standalone DOM test harness
    try {
      return Boolean(chrome.runtime && chrome.runtime.id);
    } catch {
      return false;
    }
  }

  function isVisible(el) {
    if (!el || !(el instanceof Element)) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function isDisabled(el) {
    if (!el) return true;
    if ('disabled' in el && el.disabled) return true;
    const aria = el.getAttribute('aria-disabled');
    return aria === 'true';
  }

  function getAccessibleLabel(el) {
    return (el.getAttribute('aria-label') || el.textContent || '').trim();
  }

  function findVisibleComposer() {
    const selectors = [
      '[contenteditable="true"][role="textbox"]',
      'rich-textarea [contenteditable="true"]',
      'textarea',
    ];
    for (const sel of selectors) {
      const nodes = document.querySelectorAll(sel);
      for (const el of nodes) {
        if (isVisible(el)) return el;
      }
    }
    return null;
  }

  function findVisibleButtons(root = document) {
    const out = [];
    const nodes = root.querySelectorAll('button, [role="button"]');
    for (const el of nodes) {
      if (isVisible(el)) out.push(el);
    }
    return out;
  }

  function isVerifiedToolApprovalDialog(dlg, mentionName = '') {
    const text = (dlg.textContent || '').trim();
    if (DANGEROUS_DIALOG_RE.test(text)) return false;
    if (dlg.matches('[data-testid="tool-approval"]')) return true;
    const cleanMention = String(mentionName || '').trim();
    if (cleanMention && text.toLowerCase().includes(cleanMention.toLowerCase())) {
      return true;
    }
    return TOOL_APPROVAL_CONTEXT_RE.test(text);
  }

  function tryClickApproveButton(mentionName = cachedSettings.mentionName) {
    if (!isExtensionAlive()) {
      observer.disconnect();
      return false;
    }
    const now = Date.now();
    if (now - lastAutoApproveAt < 1500) return false;

    const dialogs = document.querySelectorAll(DIALOG_SEL);
    for (const dlg of dialogs) {
      if (!isVisible(dlg)) continue;
      if (!isVerifiedToolApprovalDialog(dlg, mentionName)) continue;
      for (const btn of findVisibleButtons(dlg)) {
        if (isDisabled(btn)) continue;
        if (APPROVE_BTN_RE.test(getAccessibleLabel(btn))) {
          btn.click();
          lastAutoApproveAt = now;
          return true;
        }
      }
    }
    return false;
  }

  function simpleHash(str) {
    let h = 2166136261;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0).toString(16);
  }

  function extractNonCodeText(turnEl) {
    if (!turnEl) return '';
    const clone = turnEl.cloneNode(true);
    if (clone instanceof Element) {
      for (const codeNode of clone.querySelectorAll('pre, code')) {
        codeNode.remove();
      }
    }
    return (clone.textContent || '').trim();
  }

  function inspectPage() {
    const url = window.location.href;
    const needsLogin = /accounts\.google\.com/i.test(url);
    const buttons = findVisibleButtons(document);
    const generating = buttons.some((b) => STOP_BTN_RE.test(getAccessibleLabel(b)));
    const composer = findVisibleComposer();
    const composerText = composer
      ? ('value' in composer && typeof composer.value === 'string'
        ? composer.value
        : composer.textContent || ''
      ).trim()
      : '';

    const turns = document.querySelectorAll(MODEL_TURN_SEL);
    const lastTurn = turns.length > 0 ? turns[turns.length - 1] : null;
    const rawTurnText = lastTurn ? (lastTurn.textContent || '').trim() : '';
    const nonCodeText = extractNonCodeText(lastTurn);
    const hasSentinel = SENTINEL_TRAILING_LINE_RE.test(nonCodeText);
    const lastTurnHash = rawTurnText ? simpleHash(`${turns.length}:${rawTurnText.slice(-300)}`) : '';

    return {
      url,
      needsLogin,
      generating,
      composerFound: Boolean(composer),
      hasDraft: composerText.length > 0,
      hasSentinel,
      lastTurnHash,
    };
  }

  async function waitForEnabledSendButton(timeoutMs = 600) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const sendBtn = findVisibleButtons(document).find(
        (b) => !isDisabled(b) && SEND_BTN_RE.test(getAccessibleLabel(b))
      );
      if (sendBtn) return sendBtn;
      await new Promise((r) => setTimeout(r, 60));
    }
    return null;
  }

  function getComposerText(composer) {
    if (!composer) return '';
    if ('value' in composer && typeof composer.value === 'string') {
      return composer.value.trim();
    }
    return (composer.innerText || composer.textContent || '').trim();
  }

  function findMentionOption(appName) {
    const target = String(appName || '').trim().toLowerCase();
    if (!target) return null;
    const selectors = [
      '[role="listbox"] [role="option"]',
      '[role="menu"] [role="menuitem"]',
      '.mat-mdc-option',
      '.cdk-overlay-container [role="option"]',
      '.cdk-overlay-container [role="menuitem"]',
    ];
    for (const sel of selectors) {
      for (const el of document.querySelectorAll(sel)) {
        if (!isVisible(el)) continue;
        const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim().toLowerCase();
        if (txt.includes(target)) return el;
      }
    }
    return null;
  }

  function isMentionMenuOpen(appName) {
    if (findMentionOption(appName)) return true;
    const composer = findVisibleComposer();
    if (!composer) return false;
    const text = getComposerText(composer);
    if (!/(?:^|\s)@[^\s]*$/.test(text)) return false;
    for (const n of document.querySelectorAll('.cdk-overlay-container [role="listbox"], .cdk-overlay-container [role="option"], .cdk-overlay-container .mat-mdc-option')) {
      if (isVisible(n)) return true;
    }
    return false;
  }

  function hasMentionChip(composer, appName) {
    const target = String(appName || '').trim().toLowerCase();
    if (!composer || !target) return false;
    const chipSelectors = [
      '[data-mention]',
      '[data-extension]',
      '.mention',
      'span[contenteditable="false"]',
      'button[aria-label]',
    ];
    for (const sel of chipSelectors) {
      for (const n of composer.querySelectorAll(sel)) {
        const txt = (n.innerText || n.textContent || n.getAttribute('aria-label') || '').trim().toLowerCase();
        if (txt.includes(target)) return true;
      }
    }
    // Also skip if user already typed `@Web AI Local MCP` explicitly
    return getComposerText(composer).toLowerCase().includes(`@${target}`);
  }

  function moveCaretToEnd(composer) {
    composer.focus();
    const tag = composer.tagName.toLowerCase();
    if (tag === 'textarea' || tag === 'input') {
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

  function insertTextAtCaret(composer, text) {
    composer.focus();
    const tag = composer.tagName.toLowerCase();
    if (tag === 'textarea' || tag === 'input') {
      const start = composer.selectionStart ?? composer.value.length;
      const end = composer.selectionEnd ?? composer.value.length;
      composer.value = composer.value.slice(0, start) + text + composer.value.slice(end);
      composer.dispatchEvent(new Event('input', { bubbles: true }));
      return;
    }
    const inserted = typeof document.execCommand === 'function'
      ? document.execCommand('insertText', false, text)
      : false;
    if (!inserted) {
      composer.textContent = (composer.textContent || '') + text;
      composer.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
    }
  }

  async function pickMentionFromMenu(appName, timeoutMs = 1800) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const opt = findMentionOption(appName);
      if (opt) {
        opt.click();
        return true;
      }
      await new Promise((r) => setTimeout(r, 100));
    }
    return false;
  }

  async function autoAttachMentionAndSend(composer, mentionName = cachedSettings.mentionName) {
    const cleanMention = String(mentionName || '').trim();
    if (!composer || !cleanMention || isAutoMentionSending) return false;
    isAutoMentionSending = true;
    try {
      moveCaretToEnd(composer);
      const curText = getComposerText(composer);
      const prefix = curText && !/\s$/.test(curText) ? ' ' : '';
      insertTextAtCaret(composer, `${prefix}@${cleanMention}`);

      const picked = await pickMentionFromMenu(cleanMention, document.hidden ? 3500 : 1800);
      await new Promise((r) => setTimeout(r, picked ? 200 : 120));

      const sendBtn = await waitForEnabledSendButton(1000);
      if (sendBtn) {
        sendBtn.click();
        return true;
      }
      composer.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true }));
      return true;
    } finally {
      isAutoMentionSending = false;
    }
  }

  async function submitResumePrompt(promptText) {
    const composer = findVisibleComposer();
    if (!composer) return false;

    composer.focus();
    const tag = composer.tagName.toLowerCase();
    const mentionName = String(cachedSettings.mentionName || 'Web AI Local MCP').trim();
    const mentionPrefix = mentionName ? `@${mentionName}` : '';
    const hasMentionPrefix = Boolean(mentionPrefix && promptText.startsWith(mentionPrefix));

    if (tag === 'textarea' || tag === 'input') {
      composer.value = promptText;
      composer.dispatchEvent(new Event('input', { bubbles: true }));
    } else {
      const sel = window.getSelection();
      if (sel) {
        const range = document.createRange();
        range.selectNodeContents(composer);
        sel.removeAllRanges();
        sel.addRange(range);
      }
      if (hasMentionPrefix) {
        insertTextAtCaret(composer, mentionPrefix);
        const picked = await pickMentionFromMenu(mentionName, document.hidden ? 3500 : 1200);
        await new Promise((r) => setTimeout(r, picked ? 180 : 80));
        const rest = promptText.slice(mentionPrefix.length);
        if (rest) insertTextAtCaret(composer, rest);
      } else {
        const inserted = typeof document.execCommand === 'function'
          ? document.execCommand('insertText', false, promptText)
          : false;
        if (!inserted) {
          composer.textContent = promptText;
          composer.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: promptText }));
        }
      }
    }

    const sendBtn = await waitForEnabledSendButton(600);
    if (sendBtn) {
      sendBtn.click();
      return true;
    }

    // Fallback: Enter key; only report success if composer cleared or generating started
    composer.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true }));
    await new Promise((r) => setTimeout(r, 150));
    const after = inspectPage();
    return !after.hasDraft || after.generating;
  }

  // Expose pure DOM helper hooks for Playwright automated E2E tests when running outside chrome.runtime
  window.__MCP_MV3_DOM__ = {
    tryClickApproveButton,
    inspectPage,
    submitResumePrompt,
    autoAttachMentionAndSend,
    hasMentionChip,
  };

  // Auto-attach @Web AI Local MCP on manual Enter or Send button click
  document.addEventListener(
    'keydown',
    (ev) => {
      if (!ev.isTrusted || !settingsLoaded || !cachedSettings.enabled || !cachedSettings.autoMention) return;
      if (ev.key !== 'Enter' || ev.shiftKey || ev.ctrlKey || ev.metaKey || ev.altKey) return;
      if (ev.isComposing || ev.keyCode === 229) return;
      const composer = findVisibleComposer();
      if (!composer || !composer.contains(ev.target)) return;
      if (isAutoMentionSending) {
        ev.preventDefault();
        ev.stopImmediatePropagation();
        return;
      }
      const mention = String(cachedSettings.mentionName || '').trim();
      if (!mention || isMentionMenuOpen(mention)) return;
      if (findVisibleButtons(document).some((b) => STOP_BTN_RE.test(getAccessibleLabel(b)))) return;
      if (getComposerText(composer).length === 0) return;
      if (hasMentionChip(composer, mention)) return;

      ev.preventDefault();
      ev.stopImmediatePropagation();
      autoAttachMentionAndSend(composer, mention).catch((err) => {
        console.warn('[MCP MV3] autoAttachMentionAndSend failed:', err);
      });
    },
    true
  );

  document.addEventListener(
    'click',
    (ev) => {
      if (!ev.isTrusted || !settingsLoaded || !cachedSettings.enabled || !cachedSettings.autoMention) return;
      const btn = ev.target && ev.target.closest
        ? ev.target.closest('button, [role="button"]')
        : null;
      if (!btn || !isVisible(btn) || isDisabled(btn)) return;
      if (!SEND_BTN_RE.test(getAccessibleLabel(btn))) return;
      const composer = findVisibleComposer();
      if (!composer) return;
      if (isAutoMentionSending) {
        ev.preventDefault();
        ev.stopImmediatePropagation();
        return;
      }
      const mention = String(cachedSettings.mentionName || '').trim();
      if (!mention) return;
      if (findVisibleButtons(document).some((b) => STOP_BTN_RE.test(getAccessibleLabel(b)))) return;
      if (getComposerText(composer).length === 0) return;
      if (hasMentionChip(composer, mention)) return;

      ev.preventDefault();
      ev.stopImmediatePropagation();
      autoAttachMentionAndSend(composer, mention).catch((err) => {
        console.warn('[MCP MV3] autoAttachMentionAndSend failed:', err);
      });
    },
    true
  );

  let observerTimer = null;
  const observer = new MutationObserver(() => {
    if (!isExtensionAlive()) {
      observer.disconnect();
      return;
    }
    if (!settingsLoaded || !cachedSettings.enabled || !cachedSettings.autoApprove) return;
    if (observerTimer) return;
    observerTimer = setTimeout(() => {
      observerTimer = null;
      if (!isExtensionAlive()) {
        observer.disconnect();
        return;
      }
      if (cachedSettings.enabled && cachedSettings.autoApprove) {
        tryClickApproveButton(cachedSettings.mentionName);
      }
    }, 350);
  });

  if (typeof chrome !== 'undefined' && chrome.storage?.local) {
    chrome.storage.local.get('settings').then(({ settings }) => {
      if (settings && typeof settings === 'object') {
        cachedSettings = { ...cachedSettings, autoMention: true, ...settings };
      } else {
        cachedSettings = { ...cachedSettings, enabled: true, autoApprove: true, autoResume: true, autoMention: true };
      }
      settingsLoaded = true;
    }).catch((err) => {
      console.warn('[MCP MV3] Failed to load settings:', err);
    });

    chrome.storage.onChanged?.addListener((changes, area) => {
      if (area === 'local' && changes.settings?.newValue) {
        cachedSettings = { ...cachedSettings, ...changes.settings.newValue };
        settingsLoaded = true;
      }
    });
  }

  if (document.body) {
    observer.observe(document.body, { childList: true, subtree: true });
  }

  if (typeof chrome !== 'undefined' && chrome.runtime?.onMessage) {
    chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
      if (sender && sender.id && sender.id !== chrome.runtime.id) {
        return false;
      }
      if (!msg || typeof msg !== 'object') return false;

      if (msg.type === 'MCP_INSPECT') {
        const mention = msg.mentionName ?? cachedSettings.mentionName;
        if (msg.autoApprove && tryClickApproveButton(mention)) {
          sendResponse({ ok: true, approved: true, state: inspectPage() });
          return false;
        }
        sendResponse({ ok: true, approved: false, state: inspectPage() });
        return false;
      }

      if (msg.type === 'MCP_SUBMIT_RESUME') {
        const promptText = String(msg.promptText || '').trim();
        const expectedTurnHash = String(msg.expectedTurnHash || '').trim();
        if (!promptText) {
          sendResponse({ ok: false, reason: 'empty_prompt' });
          return false;
        }
        const snap = inspectPage();
        if (
          snap.hasDraft
          || snap.generating
          || snap.needsLogin
          || !snap.composerFound
          || !snap.hasSentinel
          || (expectedTurnHash && snap.lastTurnHash !== expectedTurnHash)
        ) {
          sendResponse({ ok: false, reason: 'precondition_changed', state: snap });
          return false;
        }
        submitResumePrompt(promptText)
          .then((sent) => sendResponse({ ok: sent, reason: sent ? 'resumed' : 'submit_failed' }))
          .catch((err) => {
            console.warn('[MCP MV3] submitResumePrompt failed:', err);
            sendResponse({ ok: false, reason: 'submit_error' });
          });
        return true;
      }

      return false;
    });
  }
})();
