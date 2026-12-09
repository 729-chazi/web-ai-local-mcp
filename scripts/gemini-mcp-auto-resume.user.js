// ==UserScript==
// @name         Gemini Web MCP 自动续接 (Web AI Local MCP Auto-Resume)
// @namespace    https://github.com/729-chazi/web-ai-local-mcp
// @version      1.1.2
// @description  监听 Gemini 网页端自动唤醒回合末尾的 [NEED_MCP_RESUME] 暗号，自动触发 @Web AI Local MCP 继续，解决子代理唤醒回合丢失本地 MCP 通道的问题（支持后台与隐藏窗口）。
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
  let lastPathname = location.pathname;
  let awaitingPostSwitchSnapshot = false;
  let pendingStableFingerprint = '';
  let pendingStableTicks = 0;
  let isTriggering = false;
  let mutationTimer = null;

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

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

  const EXPLICIT_RESUME_PROMPT_RE =
    /(?:请|麻烦|直接)[^\n。！？!?.]{0,16}(?:回复|发送|输入)[^\n。！？!?.]{0,24}(?:继续[^\n。！？!?.]{0,12}@?Web AI Local MCP|@?Web AI Local MCP[^\n。！？!?.]{0,12}继续)/i;

  function hasStandaloneSentinel(text) {
    if (!text) return false;
    const lines = text
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter((line) => line.length > 0);
    if (lines.length === 0) return false;
    // 检查末尾 3 条非空行，避免 Gemini 在回复底部附带「已完成 / 所有子智能体均已完成」状态条时遮住暗号
    const tailLines = lines.slice(-3);
    if (tailLines.some((line) => line === CONFIG.sentinel)) return true;
    // 兼容升级前开启的旧会话：未收到新版 SERVER_INSTRUCTIONS 时可能直接写出「请回复 继续 @Web AI Local MCP」
    return tailLines.some((line) => EXPLICIT_RESUME_PROMPT_RE.test(line));
  }

  function getComposerText(composer) {
    if (!composer) return '';
    if (composer.tagName === 'TEXTAREA' || composer.tagName === 'INPUT') {
      return String(composer.value || '').trim();
    }
    return String(composer.innerText || composer.textContent || '').trim();
  }

  async function triggerAutoResume() {
    const composer = findComposer();
    if (!composer) return { ok: false, reason: 'no_composer' };
    if (getComposerText(composer).length > 0) {
      return { ok: false, reason: 'draft_present' };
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
    if (location.pathname !== lastPathname) {
      lastPathname = location.pathname;
      consecutiveCount = 0;
      pendingStableFingerprint = '';
      pendingStableTicks = 0;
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
    if (!enabled || isTriggering) return;
    if (consecutiveCount >= CONFIG.maxConsecutive) {
      updatePill();
      return;
    }
    if (Date.now() - lastTriggerAt < CONFIG.cooldownMs) return;
    if (isGenerating()) {
      pendingStableFingerprint = '';
      pendingStableTicks = 0;
      return;
    }

    const latest = getLatestModelResponse();
    if (!latest || !latest.text) return;

    // 仅当最后一条非空行精确为 [NEED_MCP_RESUME] 时触发，避免正文提及误触发
    if (!hasStandaloneSentinel(latest.text)) {
      pendingStableFingerprint = '';
      pendingStableTicks = 0;
      return;
    }

    const tail = latest.text.slice(-260);
    const fingerprint = `${location.pathname}::${latest.count}::${tail}`;
    if (fingerprint === lastHandledFingerprint) return;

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
    updatePill('正在续接...');
    try {
      const outcome = await triggerAutoResume();
      if (outcome.ok) {
        lastHandledFingerprint = fingerprint;
        consecutiveCount += 1;
        lastTriggerAt = Date.now();
        updatePill(`已续接 (${consecutiveCount})`);
      } else if (outcome.reason === 'draft_present') {
        lastHandledFingerprint = fingerprint;
        updatePill('有草稿已跳过');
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
        if (enabled && !isTriggering) pollLoop();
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
    startBackgroundHeartbeat();
    if (document.body) {
      const observer = new MutationObserver(() => {
        if (enabled && !isTriggering) scheduleMutationCheck();
      });
      observer.observe(document.body, { childList: true, subtree: true, characterData: true });
    }
    document.addEventListener('visibilitychange', () => {
      if (enabled && !isTriggering) scheduleMutationCheck();
    });
  }, 1500);
})();
