// ==UserScript==
// @name         Gemini Web MCP 自动续接 (Web AI Local MCP Auto-Resume)
// @namespace    https://github.com/729-chazi/web-ai-local-mcp
// @version      1.0.0
// @description  监听 Gemini 网页端自动唤醒回合末尾的 [NEED_MCP_RESUME] 暗号，自动触发 @Web AI Local MCP 继续，解决子代理唤醒回合丢失本地 MCP 通道的问题。
// @author       web-ai-local-mcp
// @match        https://gemini.google.com/*
// @grant        none
// @run-at       document-idle
// ==/UserScript==

(() => {
  'use strict';

  const CONFIG = {
    sentinel: '[NEED_MCP_RESUME]',
    appMentionName: 'Web AI Local MCP',
    resumeSuffix: '继续',
    pollIntervalMs: 1500,
    cooldownMs: 10000,
    maxConsecutive: 30,
    storageKey: 'web_ai_local_mcp_auto_resume_enabled',
  };

  let enabled = localStorage.getItem(CONFIG.storageKey) !== 'false';
  let consecutiveCount = 0;
  let lastTriggerAt = 0;
  let lastHandledFingerprint = '';
  let isTriggering = false;

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden' && parseFloat(style.opacity || '1') > 0;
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
      'div.ql-editor[contenteditable="true"]',
      '[role="textbox"][contenteditable="true"]',
      'textarea[aria-label]',
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (el && isVisible(el)) return el;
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
    const ok = document.execCommand('insertText', false, text);
    if (!ok) {
      composer.textContent = (composer.textContent || '') + text;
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
      document.execCommand('delete', false);
    }
    if ((composer.innerText || '').trim()) {
      composer.textContent = '';
      composer.dispatchEvent(new Event('input', { bubbles: true }));
    }
  }

  async function triggerAutoResume() {
    const composer = findComposer();
    if (!composer) return false;

    clearComposer(composer);
    await sleep(120);

    // 先输入 @Web AI Local MCP 触发官方连接器联想菜单
    insertTextIntoComposer(composer, `@${CONFIG.appMentionName}`);

    let pickedMention = false;
    const deadline = Date.now() + 1400;
    while (Date.now() < deadline) {
      const option = findMentionOption(CONFIG.appMentionName);
      if (option) {
        option.click();
        pickedMention = true;
        break;
      }
      await sleep(100);
    }

    await sleep(pickedMention ? 220 : 120);
    insertTextIntoComposer(composer, ` ${CONFIG.resumeSuffix}`);
    await sleep(260);

    const sendBtn = findSendButton();
    if (sendBtn) {
      sendBtn.click();
      return true;
    }

    // 兜底模拟 Enter 发送
    composer.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true })
    );
    return true;
  }

  function createStatusPill() {
    const id = 'web-ai-local-mcp-resume-pill';
    if (document.getElementById(id)) return;
    const pill = document.createElement('button');
    pill.id = id;
    pill.type = 'button';
    pill.style.cssText = [
      'position:fixed',
      'right:18px',
      'bottom:18px',
      'z-index:2147483640',
      'padding:7px 12px',
      'border-radius:999px',
      'border:1px solid rgba(148,163,184,0.38)',
      'background:rgba(15,23,42,0.88)',
      'color:#f8fafc',
      'font-size:12px',
      'font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif',
      'cursor:pointer',
      'box-shadow:0 4px 14px rgba(0,0,0,0.28)',
      'backdrop-filter:blur(8px)',
      'transition:opacity 0.15s ease',
    ].join(';');
    pill.title = '点击切换 MCP 自动续接开关；按住 Shift 点击清零计数';
    pill.addEventListener('click', (ev) => {
      if (ev.shiftKey) {
        consecutiveCount = 0;
        updatePill();
        return;
      }
      enabled = !enabled;
      localStorage.setItem(CONFIG.storageKey, String(enabled));
      if (enabled) consecutiveCount = 0;
      updatePill();
    });
    document.body.appendChild(pill);
    updatePill();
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
    if (!enabled || isTriggering) return;
    if (consecutiveCount >= CONFIG.maxConsecutive) {
      updatePill();
      return;
    }
    if (Date.now() - lastTriggerAt < CONFIG.cooldownMs) return;
    if (isGenerating()) return;

    const latest = getLatestModelResponse();
    if (!latest || !latest.text) return;

    // 仅检测回复末尾 260 字符内是否包含暗号，避免误触发前文引用
    const tail = latest.text.slice(-260);
    if (!tail.includes(CONFIG.sentinel)) return;

    const fingerprint = `${location.pathname}::${latest.count}::${tail}`;
    if (fingerprint === lastHandledFingerprint) return;

    isTriggering = true;
    lastHandledFingerprint = fingerprint;
    updatePill('正在续接...');
    try {
      const ok = await triggerAutoResume();
      if (ok) {
        consecutiveCount += 1;
        lastTriggerAt = Date.now();
        updatePill(`已续接 (${consecutiveCount})`);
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

  // 启动时先把当前页面已有的最新一条标记为已读，避免刷新页面时误触发旧暗号
  setTimeout(() => {
    const initResp = getLatestModelResponse();
    if (initResp && initResp.text && initResp.text.slice(-260).includes(CONFIG.sentinel)) {
      lastHandledFingerprint = `${location.pathname}::${initResp.count}::${initResp.text.slice(-260)}`;
    }
    createStatusPill();
    setInterval(pollLoop, CONFIG.pollIntervalMs);
  }, 1500);
})();
