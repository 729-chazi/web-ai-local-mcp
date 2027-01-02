/**
 * Content script for Web AI Local MCP — Gemini Helper (MV3 v3.0).
 *
 * Safe DOM creation only (no raw HTML injection or dynamic code execution). Full legacy parity:
 * 1. Tiered permission auto-approve (ALWAYS > ONCE > PLAIN) with Shadow DOM
 *    traversal, icon-stripped text extraction, reject-sibling guard, browser
 *    permission blocklist, pointer-event click synthesis, and per-button cooldown.
 * 2. Model lock (`ensureLockedModel`) supporting 2-level thinking submenu
 *    (`Pro 高` / `Flash`), Task-mode detection, and pre-send enforcement.
 * 3. Auto-attach `@Web AI Local MCP` on manual Enter / Send click.
 * 4. Sentinel detection with Markdown decorator stripping + natural-language
 *    fallback + blocker guard.
 * 5. One-click new-window handoff prefill + Shadow DOM floating status bar
 *    synced with local bridge headless-resume status (`无头处理中` / `无头已完成`).
 */

(() => {
  if (window.__MCP_MV3_HELPER_LOADED__) return;
  window.__MCP_MV3_HELPER_LOADED__ = true;

  const APPROVE_ALWAYS_RE = /^(始终允许|总是允许|一律允许|always\s+allow(?:\s+for\s+this\s+chat|\s+always)?|allow\s+always)$/i;
  const APPROVE_ONCE_RE = /^(允许一次|仅允许一次|本次允许|allow\s+once|allow\s+this\s+time)$/i;
  const APPROVE_PLAIN_RE = /^(允许|同意|allow|approve)$/i;
  const APPROVE_NEGATIVE_RE = /(deny|don't\s+allow|do\s+not\s+allow|decline|reject|cancel|block|disallow|不允许|拒绝|取消|暂不|阻止)/i;
  const REJECT_SIBLING_RE = /^(cancel|deny|decline|reject|don't\s+allow|do\s+not\s+allow|no|close|取消|拒绝|不允许|暂不|关闭)$/i;
  const STOP_EXPLICIT_SEL = [
    'button[aria-label*="Stop" i]',
    'button[aria-label*="停止"]',
    'button[mattooltip*="Stop" i]',
    'button[mattooltip*="停止"]',
    '.stop-icon',
  ].join(', ');
  const STOP_INPUT_RE = /^(?:stop(?:\s+(?:generating|response|responding))?|停止(?:生成|回复|回答)?|中止(?:生成|回复)?)$/i;
  const STOP_EXCLUDE_ANCESTOR_SEL = 'conversations-list, model-response, user-query, nav, aside, header, mat-sidenav, [role="navigation"], mat-dialog-container, [role="dialog"]';
  const INPUT_AREA_SEL = 'input-container, input-area-v2, .input-area-container, [data-testid="input-area"]';
  const SEND_BTN_RE = /(send|submit|发送|提交)/i;
  const SEND_BTN_FORBIDDEN_RE = /(feedback|report|help|反馈|举报|帮助)/i;
  const STRONG_MCP_CONTEXT_RE = /(web\s*ai\s*local\s*mcp|local\s*mcp|mcp\s*server|扩展程序|本地工具|search_files|list_files|run_command|mcp\s*handoff|关联应用|connected\s*app)/i;
  const TOOL_APPROVAL_CONTEXT_RE = /(web ai local mcp|\bmcp\b|tool call|run tool|allow .* to access|允许.*工具|调用.*工具|外部工具|扩展程序|关联应用|connected\s*app)/i;
  const DANGEROUS_DIALOG_RE = /(delete chat|delete conversation|permanently delete|delete gem|sign out|log out|disconnect|删除对话|删除会话|永久删除|注销|退出登录|取消订阅|delete account)/i;
  const BROWSER_PERM_RE = /(cookie|notification|clipboard|camera|microphone|geolocation|usb|midi|screen\s*share|通知|剪贴板|摄像头|麦克风|位置信息)/i;
  const BLOCKER_PROMPT_RE = /(请先确认|需要你(?:亲自|手动)|人工介入|需要人工|请手动登录|验证码|captcha|2fa|two-factor|please confirm before|need your confirmation|cannot proceed without your)/i;
  const EXPLICIT_RESUME_PROMPT_RE = /(请回复[「"'“]?继续[」"'”]?|回复[「"'“]?继续[」"'”]?以继续|reply\s+["']?continue["']?\s+to\s+resume|please\s+send\s+["']?continue["']?)/i;
  const UNMOUNTED_MCP_RE = /(未挂载|没有挂载|无法调用|需要重新挂载|自动唤醒回合).{0,24}(本地工具|本地\s*mcp|web\s*ai\s*local\s*mcp)|(本地工具|本地\s*mcp|web\s*ai\s*local\s*mcp).{0,24}(未挂载|没有挂载|未连接|无法调用)/i;
  const DIALOG_SEL = '[data-testid="tool-approval"], [role="dialog"], [role="alertdialog"], dialog, mat-dialog-container, [aria-modal="true"], .cdk-overlay-pane, [class*="confirmation" i], [class*="permission" i]';
  const MODEL_TURN_SEL = 'model-response, [data-turn-role="model"], [data-testid="model-response"], .model-response-text';
  const MODEL_PICKER_SEL = [
    '[data-test-id="bard-mode-menu-button"]',
    'bard-mode-switcher button',
    '[data-test-id*="model-picker" i] button',
    '[data-test-id*="mode-switcher" i] button',
    'button.input-area-switch',
  ].join(', ');
  const MODEL_PICKER_FORBIDDEN_RE = /(send|stop|submit|upload|attach|mic|voice|record|settings|sign\s*out|delete|share|new\s*chat|rename|pin|menu|help|feedback|upgrade|subscribe|account|profile|conversation|more\s*options|tools|extension|research|canvas|create|发送|停止|提交|上传|附件|语音|设置|退出|删除|分享|新对话|重命名|菜单|帮助|反馈|升级|订阅|账号|账户|更多|选项|工具|扩展|研究|画布)/i;
  const MODEL_UPGRADE_RE = /(upgrade|subscribe|gemini\s+advanced|升级|订阅)/i;
  const MODEL_QUOTA_HINT_RE = /(?:用量限额|限额重置|额度已满|已达上限|usage\s*limit|limit\s*resets|quota\s*(?:exceeded|reached)|resets\s*(?:at|in))/i;
  const ICON_CLASS_RE = /(?:^|\s)(?:material-icons|material-symbols|google-symbols|mat-icon)(?:[^\s]*)/i;
  const BLOCK_LINE_TAGS = new Set(['DIV', 'P', 'LI', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'SECTION', 'ARTICLE', 'HEADER', 'FOOTER']);
  const EMAIL_IN_TEXT_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/;
  const PAGE_LOAD_SETTLE_MS = 3500;
  const FOREGROUND_POLL_MS = 1500;

  let settingsLoaded = false;
  let cachedSettings = {
    enabled: false,
    autoApprove: false,
    autoResume: false,
    autoMention: false,
    modelLockEnabled: true,
    modelLockTarget: 'Pro 高',
    modelLockUserCustomized: false,
    headlessFallback: true,
    showFloatingBar: true,
    mentionName: 'Web AI Local MCP',
    resumeText: '继续',
  };
  let bridgeState = {
    delegateManaged: false,
    delegateRetired: false,
    headlessPhase: '',
    headlessResumeCount: 0,
    headlessLastResumedAt: 0,
    watcherEnabled: true,
    handoffRecommended: false,
    handoffSessionKb: 0,
  };
  let lastAutoApproveAt = 0;
  let autoApproveCount = 0;
  const buttonCooldowns = new WeakMap();
  let isAutoMentionSending = false;
  let inFlightModelLock = null;
  let floatingBarHost = null;
  let floatingButtons = null;
  let approveFlashNote = '';
  let approveFlashTimer = null;
  let lockFlashNote = '';
  let lockFlashTimer = null;
  let resumeFlashNote = '';
  let resumeFlashTimer = null;

  // Route & page-load settle / initial-sentinel suppression / stability state
  let pageLoadCompleteAt = document.readyState === 'complete' ? Date.now() : 0;
  let lastRoutePath = window.location.pathname;
  let routeBaselineCaptured = false;
  let initialSuppressedTurnHash = '';
  let wasGeneratingOnRoute = false;
  let lastSentinelSeenHash = '';
  let lastSentinelSeenCount = 0;
  let lastSentinelSeenAt = 0;

  // Passive model-lock backoff state
  let passiveNotFoundKey = '';
  let passiveNotFoundCount = 0;
  let lastPassiveLockAt = 0;
  let blurSyncTimer = null;
  let lastForegroundTickSentAt = 0;

  if (!pageLoadCompleteAt) {
    window.addEventListener('load', () => {
      if (!pageLoadCompleteAt) pageLoadCompleteAt = Date.now();
    }, { once: true });
  }

  function resetPassiveModelLockBackoff() {
    passiveNotFoundKey = '';
    passiveNotFoundCount = 0;
  }

  function syncRouteState() {
    const curPath = window.location.pathname;
    if (curPath !== lastRoutePath) {
      const wasBareNewChat = /^\/(?:u\/\d+\/)?app\/?$/.test(lastRoutePath);
      const isConvRoute = /^\/(?:u\/\d+\/)?app\/[A-Za-z0-9_-]{4,128}(?:\/|$)/.test(curPath);
      const preserveGeneration = wasBareNewChat && isConvRoute && wasGeneratingOnRoute;
      lastRoutePath = curPath;
      if (!preserveGeneration) {
        pageLoadCompleteAt = Date.now();
      }
      routeBaselineCaptured = preserveGeneration;
      initialSuppressedTurnHash = '';
      wasGeneratingOnRoute = preserveGeneration;
      lastSentinelSeenHash = '';
      lastSentinelSeenCount = 0;
      lastSentinelSeenAt = 0;
      inferredTaskModeRoute = '';
      resetPassiveModelLockBackoff();
    }
  }

  function flashApproveButton(note, ms = 2500) {
    approveFlashNote = String(note || '');
    if (approveFlashTimer) clearTimeout(approveFlashTimer);
    updateFloatingBarUI();
    if (approveFlashNote) {
      approveFlashTimer = setTimeout(() => {
        approveFlashTimer = null;
        approveFlashNote = '';
        updateFloatingBarUI();
      }, ms);
    }
  }

  function flashLockButton(note, ms = 4500) {
    lockFlashNote = String(note || '');
    if (lockFlashTimer) clearTimeout(lockFlashTimer);
    updateFloatingBarUI();
    if (lockFlashNote) {
      lockFlashTimer = setTimeout(() => {
        lockFlashTimer = null;
        lockFlashNote = '';
        updateFloatingBarUI();
      }, ms);
    }
  }

  function flashResumeButton(note, ms = 2200) {
    resumeFlashNote = String(note || '');
    if (resumeFlashTimer) clearTimeout(resumeFlashTimer);
    updateFloatingBarUI();
    if (resumeFlashNote) {
      resumeFlashTimer = setTimeout(() => {
        resumeFlashTimer = null;
        resumeFlashNote = '';
        updateFloatingBarUI();
      }, ms);
    }
  }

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
      for (const n of document.querySelectorAll(sel)) {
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

  function sendPageSyncToBackground({ foregroundVisible = null, resetBackoff = false } = {}) {
    if (!RUNNING_IN_EXTENSION || !isExtensionAlive() || !chrome.runtime?.sendMessage) return;
    const composer = findVisibleComposer();
    const hasDraft = Boolean(composer && getComposerText(composer).length > 0);
    chrome.runtime.sendMessage({
      type: 'MCP_PAGE_SYNC',
      accountEmail: detectCurrentGoogleEmail(),
      hasDraft,
      foregroundVisible: foregroundVisible !== null ? foregroundVisible : !document.hidden,
      resetBackoff,
    }).then((res) => {
      if (res?.bridgeState) {
        bridgeState = { ...bridgeState, ...res.bridgeState };
        updateFloatingBarUI();
      }
    }).catch(() => {});
  }

  function notifyResetBackoff() {
    if (!RUNNING_IN_EXTENSION || !isExtensionAlive() || !chrome.runtime?.sendMessage) return;
    const composer = findVisibleComposer();
    const hasDraft = Boolean(composer && getComposerText(composer).length > 0);
    chrome.runtime.sendMessage({
      type: 'MCP_RESET_BACKOFF',
      accountEmail: detectCurrentGoogleEmail(),
      hasDraft,
    }).catch(() => {});
  }

  const RUNNING_IN_EXTENSION = typeof chrome !== 'undefined' && Boolean(chrome.runtime && chrome.runtime.id);

  function isExtensionAlive() {
    if (!RUNNING_IN_EXTENSION) return true;
    try {
      return Boolean(chrome.runtime && chrome.runtime.id);
    } catch {
      return false;
    }
  }

  function isVisible(el, { allowHiddenDoc = false, allowZeroOpacity = false } = {}) {
    if (!el || !(el instanceof Element)) return false;
    if (el.hidden || el.getAttribute('aria-hidden') === 'true') return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden') {
      return false;
    }
    const inModal = Boolean(el.closest && el.closest('[role="dialog"], [role="alertdialog"], dialog, mat-dialog-container, [aria-modal="true"], [data-testid="tool-approval"]'));
    if (Number(style.opacity) === 0 && !(allowZeroOpacity || (allowHiddenDoc && document.hidden) || inModal)) {
      return false;
    }
    let cur = parentOrShadowHost(el);
    while (cur && cur !== document.documentElement) {
      if (cur instanceof Element) {
        if (cur.hidden || cur.getAttribute('aria-hidden') === 'true') return false;
        const ps = window.getComputedStyle(cur);
        if (ps && (ps.display === 'none' || ps.visibility === 'hidden')) return false;
      }
      cur = parentOrShadowHost(cur);
    }
    if (allowHiddenDoc && document.hidden) {
      return true;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function isDisabled(el) {
    if (!el) return true;
    if ('disabled' in el && el.disabled) return true;
    return el.getAttribute('aria-disabled') === 'true';
  }

  function getCleanButtonText(el) {
    if (!el) return '';
    const clone = el.cloneNode(true);
    if (clone instanceof Element) {
      for (const n of clone.querySelectorAll('mat-icon, svg, [aria-hidden="true"], .material-icons, .material-symbols-outlined, .material-symbols-rounded, .google-symbols')) {
        n.remove();
      }
      for (const br of clone.querySelectorAll('br')) {
        br.replaceWith(' ');
      }
      for (const b of clone.querySelectorAll('div, p, span, li, section, header')) {
        b.append(' ');
      }
    }
    const txt = (clone.textContent || '').replace(/\s+/g, ' ').trim();
    return txt || (el.getAttribute('aria-label') || '').trim();
  }

  function getAccessibleLabel(el) {
    return (el.getAttribute('aria-label') || getCleanButtonText(el) || '').trim();
  }

  function parentOrShadowHost(el) {
    if (!el) return null;
    if (el.parentElement) return el.parentElement;
    const root = el.getRootNode && el.getRootNode();
    return root && root.host ? root.host : null;
  }

  function collectVisibleButtons(root = document, { allowHiddenDoc = false } = {}, out = []) {
    if (!root || !root.querySelectorAll) return out;
    for (const el of root.querySelectorAll('button, [role="button"]')) {
      if (isVisible(el, { allowHiddenDoc })) out.push(el);
    }
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot && el.id !== 'web-ai-local-mcp-floating-host') {
        collectVisibleButtons(el.shadowRoot, { allowHiddenDoc }, out);
      }
    }
    return out;
  }

  function isPageGenerating() {
    for (const el of document.querySelectorAll(STOP_EXPLICIT_SEL)) {
      if (!isVisible(el) || isDisabled(el)) continue;
      if (el.closest(STOP_EXCLUDE_ANCESTOR_SEL)) continue;
      return true;
    }
    for (const area of document.querySelectorAll(INPUT_AREA_SEL)) {
      if (!isVisible(area)) continue;
      const btns = collectVisibleButtons(area);
      if (btns.some((b) => !isDisabled(b) && STOP_INPUT_RE.test(getAccessibleLabel(b)))) return true;
    }
    return false;
  }

  function isSendButton(btn) {
    if (!btn || btn.nodeType !== 1) return false;
    if (btn.closest && btn.closest('nav, aside, header, model-response, user-query, mat-dialog-container, [role="dialog"]')) {
      return false;
    }
    const label = getAccessibleLabel(btn);
    const tooltip = btn.getAttribute ? (btn.getAttribute('mattooltip') || '') : '';
    if (SEND_BTN_FORBIDDEN_RE.test(label) || (tooltip && SEND_BTN_FORBIDDEN_RE.test(tooltip))) {
      return false;
    }
    if (btn.classList && btn.classList.contains('send-button')) return true;
    if (tooltip && SEND_BTN_RE.test(tooltip)) return true;
    return SEND_BTN_RE.test(label);
  }

  function findVisibleComposer() {
    const selectors = [
      'rich-textarea div.ql-editor[contenteditable="true"]',
      'input-container div.ql-editor[contenteditable="true"]',
      'main div.ql-editor[contenteditable="true"]',
      'main [role="textbox"][contenteditable="true"]',
      'main textarea[aria-label]',
      '[contenteditable="true"][role="textbox"]',
      'rich-textarea [contenteditable="true"]',
      'textarea',
    ];
    for (const sel of selectors) {
      for (const el of document.querySelectorAll(sel)) {
        if (!isVisible(el)) continue;
        if (el.closest('mat-dialog-container, [role="dialog"], nav, aside')) continue;
        return el;
      }
    }
    return null;
  }

  function classifyApproveLabel(label) {
    const clean = String(label || '').replace(/\s+/g, ' ').trim();
    if (!clean || APPROVE_NEGATIVE_RE.test(clean)) return 0;
    if (APPROVE_ALWAYS_RE.test(clean)) return 1;
    if (APPROVE_ONCE_RE.test(clean)) return 2;
    if (APPROVE_PLAIN_RE.test(clean)) return 3;
    return 0;
  }

  function findPermissionContainer(btn) {
    let cur = btn;
    for (let i = 0; i < 10 && cur; i += 1) {
      if (cur.matches && cur.matches(DIALOG_SEL)) return cur;
      cur = parentOrShadowHost(cur);
    }
    cur = parentOrShadowHost(btn);
    for (let i = 0; i < 10 && cur && cur !== document.body; i += 1) {
      const btns = collectVisibleButtons(cur, { allowHiddenDoc: true });
      if (btns.length >= 2 && btns.length <= 10) {
        const hasReject = btns.some((b) => REJECT_SIBLING_RE.test(getCleanButtonText(b)));
        if (hasReject) return cur;
      }
      cur = parentOrShadowHost(cur);
    }
    return null;
  }

  function clickPointerElement(el) {
    if (!el) return;
    try {
      if (typeof el.focus === 'function') {
        el.focus({ preventScroll: true });
      }
    } catch {}
    const PointerCtor = typeof PointerEvent === 'function' ? PointerEvent : MouseEvent;
    for (const evType of ['pointerdown', 'mousedown', 'pointerup', 'mouseup']) {
      const isPtr = evType.startsWith('pointer');
      const Ctor = isPtr ? PointerCtor : MouseEvent;
      const init = isPtr
        ? { bubbles: true, cancelable: true, view: window, isPrimary: true, button: 0, buttons: evType.endsWith('down') ? 1 : 0 }
        : { bubbles: true, cancelable: true, view: window, button: 0, buttons: evType.endsWith('down') ? 1 : 0 };
      try {
        el.dispatchEvent(new Ctor(evType, init));
      } catch {}
    }
    try {
      if (typeof el.click === 'function') {
        el.click();
        return;
      }
    } catch {}
    el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true, view: window }));
  }

  function tryClickApproveButton(mentionName = cachedSettings.mentionName) {
    if (!isExtensionAlive()) {
      observer.disconnect();
      return false;
    }
    const now = Date.now();
    if (now - lastAutoApproveAt < 650) return false;

    const cleanMention = String(mentionName || '').trim().toLowerCase();
    const candidates = [];
    const containerButtonsCache = new Map();

    for (const btn of collectVisibleButtons(document, { allowHiddenDoc: true })) {
      if (isDisabled(btn)) continue;
      const prevBtnAt = buttonCooldowns.get(btn) || 0;
      if (now - prevBtnAt < 4000) continue;

      const label = getCleanButtonText(btn);
      const tier = classifyApproveLabel(label);
      if (!tier) continue;

      const container = findPermissionContainer(btn);
      if (!container) continue;

      const ctxText = (container.textContent || '').trim().slice(-2400);
      if (DANGEROUS_DIALOG_RE.test(ctxText)) continue;

      const isExplicitTestDlg = Boolean(container.matches && container.matches('[data-testid="tool-approval"]'));
      const hasStrongMcp = isExplicitTestDlg
        || (cleanMention && ctxText.toLowerCase().includes(cleanMention))
        || STRONG_MCP_CONTEXT_RE.test(ctxText);
      const hasPositive = hasStrongMcp || TOOL_APPROVAL_CONTEXT_RE.test(ctxText);

      if (BROWSER_PERM_RE.test(ctxText) && !hasStrongMcp) continue;

      let siblings = containerButtonsCache.get(container);
      if (!siblings) {
        siblings = collectVisibleButtons(container, { allowHiddenDoc: true });
        containerButtonsCache.set(container, siblings);
      }
      const hasRejectSibling = siblings.some((b) => b !== btn && REJECT_SIBLING_RE.test(getCleanButtonText(b)));

      if (tier === 1) {
        if (!hasStrongMcp && !(hasPositive && hasRejectSibling)) continue;
      } else {
        if (!hasStrongMcp && !(hasPositive && hasRejectSibling)) continue;
        if (!isExplicitTestDlg && !hasRejectSibling) continue;
      }

      const inDialog = Boolean(container.matches && container.matches(DIALOG_SEL));
      candidates.push({ btn, tier, inDialog, label });
    }

    if (candidates.length === 0) return false;
    candidates.sort((a, b) => (a.tier - b.tier) || (Number(b.inDialog) - Number(a.inDialog)));
    const winner = candidates[0];
    clickPointerElement(winner.btn);
    lastAutoApproveAt = now;
    buttonCooldowns.set(winner.btn, now);
    autoApproveCount += 1;
    flashApproveButton(`已点 ${winner.label}`);
    notifyResetBackoff();
    return true;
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

  function hasStandaloneSentinel(nonCodeText) {
    const text = String(nonCodeText || '').trim();
    if (!text) return false;
    const lines = text
      .split(/\r?\n/)
      .map((l) => l.replace(/^[>*_~`•\-\s]+|[>*_~`•\-\s]+$/g, '').trim())
      .filter(Boolean);
    const tail = lines.slice(-5);
    if (tail.some((l) => l === '[NEED_MCP_RESUME]')) return true;
    const joined = tail.join('\n');
    if (BLOCKER_PROMPT_RE.test(joined)) return false;
    return EXPLICIT_RESUME_PROMPT_RE.test(joined) || UNMOUNTED_MCP_RE.test(joined);
  }

  function hasPageLoadingIndicator() {
    const sels = 'mat-progress-bar, mat-spinner, mat-progress-spinner, [role="progressbar"]';
    for (const el of document.querySelectorAll(sels)) {
      if (!el || (floatingBarHost && floatingBarHost.contains(el))) continue;
      if (el.closest('model-response, user-query, nav, aside, mat-sidenav, [role="navigation"], mat-dialog-container, [role="dialog"]')) {
        continue;
      }
      if (isVisible(el)) return true;
    }
    return false;
  }

  function isPageReadyForAutoResume() {
    if (document.readyState !== 'complete') return { ok: false, reason: 'page_loading' };
    if (!pageLoadCompleteAt) pageLoadCompleteAt = Date.now();
    if (Date.now() - pageLoadCompleteAt < PAGE_LOAD_SETTLE_MS) {
      return { ok: false, reason: 'page_settling' };
    }
    if (hasPageLoadingIndicator()) return { ok: false, reason: 'page_loading' };
    if (!findVisibleComposer()) return { ok: false, reason: 'no_composer' };
    if (cachedSettings.modelLockEnabled && cachedSettings.modelLockTarget && !getCurrentModelPickerLabel()) {
      return { ok: false, reason: 'picker_loading' };
    }
    return { ok: true, reason: 'ready' };
  }

  function inspectPage({ advanceStability = true } = {}) {
    syncRouteState();
    const now = Date.now();
    const url = window.location.href;
    const needsLogin = /accounts\.google\.com/i.test(url);
    const generating = isPageGenerating();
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
    const hasSentinel = hasStandaloneSentinel(nonCodeText);
    const lastTurnHash = rawTurnText ? simpleHash(`${turns.length}:${rawTurnText.slice(-300)}`) : '';

    if (generating) {
      wasGeneratingOnRoute = true;
      initialSuppressedTurnHash = '';
      lastSentinelSeenHash = '';
      lastSentinelSeenCount = 0;
      lastSentinelSeenAt = 0;
    } else if (!routeBaselineCaptured && lastTurnHash) {
      routeBaselineCaptured = true;
      if (hasSentinel && !wasGeneratingOnRoute) {
        initialSuppressedTurnHash = lastTurnHash;
      }
    } else if (initialSuppressedTurnHash && lastTurnHash && lastTurnHash !== initialSuppressedTurnHash) {
      initialSuppressedTurnHash = '';
    }

    const initialSentinelSuppressed = Boolean(
      hasSentinel && initialSuppressedTurnHash && lastTurnHash === initialSuppressedTurnHash
    );

    if (advanceStability) {
      if (hasSentinel && lastTurnHash && !generating && !initialSentinelSuppressed) {
        if (lastTurnHash === lastSentinelSeenHash) {
          if (now - lastSentinelSeenAt >= 1000) {
            lastSentinelSeenCount += 1;
            lastSentinelSeenAt = now;
          }
        } else {
          lastSentinelSeenHash = lastTurnHash;
          lastSentinelSeenCount = 1;
          lastSentinelSeenAt = now;
        }
      } else {
        lastSentinelSeenHash = '';
        lastSentinelSeenCount = 0;
        lastSentinelSeenAt = 0;
      }
    }

    const readiness = isPageReadyForAutoResume();
    return {
      url,
      needsLogin,
      generating,
      composerFound: Boolean(composer),
      hasDraft: composerText.length > 0,
      hasSentinel,
      lastTurnHash,
      pageReady: readiness.ok,
      pageNotReadyReason: readiness.ok ? '' : readiness.reason,
      initialSentinelSuppressed,
      sentinelStable: lastSentinelSeenCount >= 2,
      foregroundVisible: !document.hidden,
      accountEmail: detectCurrentGoogleEmail(),
    };
  }

  // --- Model Lock (`ensureLockedModel`) ---
  function parseModelTarget(raw) {
    const full = String(raw || '').trim();
    if (!full || /^(auto|off|default)$/i.test(full)) {
      return { full: '', baseModel: '', thinkingLevel: '', levelAliases: [] };
    }
    const m = full.match(/^(.*?)\s+(高|中|低|high|medium|low)$/i);
    if (!m) return { full, baseModel: full, thinkingLevel: '', levelAliases: [] };
    const lvl = m[2].toLowerCase();
    const map = {
      高: ['高', 'high'],
      high: ['高', 'high'],
      中: ['中', 'medium'],
      medium: ['中', 'medium'],
      低: ['低', 'low'],
      low: ['低', 'low'],
    };
    return { full, baseModel: m[1].trim(), thinkingLevel: lvl, levelAliases: map[lvl] || [lvl] };
  }

  const TASK_MODE_LABEL_RE = /^(?:任务|任務|tasks?|task\s*mode|任务模式|任務模式)$/i;
  const CHAT_MODE_LABEL_RE = /^(?:对话|對話|聊天|chat|chat\s*mode|对话模式|對話模式)$/i;
  let inferredTaskModeRoute = '';
  let lastObservedPageMode = '';

  function isModeButtonSelected(btn) {
    if (!btn) return false;
    return (
      btn.getAttribute('aria-pressed') === 'true'
      || btn.getAttribute('aria-selected') === 'true'
      || btn.getAttribute('aria-checked') === 'true'
    );
  }

  function detectGeminiPageMode() {
    const scopeRoots = Array.from(
      document.querySelectorAll('input-area-v2, input-container, chat-window, main')
    );
    const roots = scopeRoots.length > 0 ? scopeRoots : [document.body || document.documentElement];
    const selector = 'button.gem-segmented-button-action, button[aria-pressed], button[aria-selected], [role="tab"], [role="radio"]';
    const seen = new Set();
    let foundChatSelected = false;
    let foundTaskSelected = false;
    let foundPairedChat = false;
    let foundPairedTask = false;

    for (const root of roots) {
      if (!root) continue;
      for (const el of root.querySelectorAll(selector)) {
        if (!el || seen.has(el)) continue;
        seen.add(el);
        if (floatingBarHost && floatingBarHost.contains(el)) continue;
        if (!isVisible(el)) continue;
        if (
          el.closest
          && el.closest('conversations-list, mat-sidenav, nav, aside, model-response, user-query, mat-dialog-container, [role="dialog"]')
        ) {
          continue;
        }
        const txt = getCleanButtonText(el);
        const aria = String(el.getAttribute('aria-label') || '').trim();
        const isTaskBtn = TASK_MODE_LABEL_RE.test(txt) || TASK_MODE_LABEL_RE.test(aria);
        const isChatBtn = CHAT_MODE_LABEL_RE.test(txt) || CHAT_MODE_LABEL_RE.test(aria);
        if (!isTaskBtn && !isChatBtn) continue;

        const parent = el.parentElement;
        const group = (
          parent
          && parent.closest
          && parent.closest('chat-spark-toggle, gem-segmented-button-row, [role="group"], [role="tablist"], [role="radiogroup"], fieldset, input-area-v2, input-container')
        ) || parent;
        const siblings = group ? Array.from(group.querySelectorAll(selector)) : [];
        const hasCounterpart = siblings.some((sib) => {
          if (!sib || sib === el || !isVisible(sib)) return false;
          const st = getCleanButtonText(sib);
          const sa = String(sib.getAttribute('aria-label') || '').trim();
          return isTaskBtn
            ? (CHAT_MODE_LABEL_RE.test(st) || CHAT_MODE_LABEL_RE.test(sa))
            : (TASK_MODE_LABEL_RE.test(st) || TASK_MODE_LABEL_RE.test(sa));
        });
        if (!hasCounterpart) continue;

        const selected = isModeButtonSelected(el);
        if (isTaskBtn) {
          foundPairedTask = true;
          if (selected) foundTaskSelected = true;
        } else if (isChatBtn) {
          foundPairedChat = true;
          if (selected) foundChatSelected = true;
        }
      }
    }

    if (foundPairedTask || foundPairedChat) {
      if (foundTaskSelected && !foundChatSelected) return 'task';
      if (foundChatSelected && !foundTaskSelected) return 'chat';
    }
    return 'unknown';
  }

  function isTaskModeActive() {
    const mode = detectGeminiPageMode();
    if (mode === 'task') return true;
    if (mode === 'chat') {
      if (inferredTaskModeRoute === window.location.pathname) inferredTaskModeRoute = '';
      return false;
    }
    return Boolean(inferredTaskModeRoute && inferredTaskModeRoute === window.location.pathname);
  }

  function getEffectiveModelLockTarget(rawTarget = cachedSettings.modelLockTarget) {
    const parsed = parseModelTarget(rawTarget);
    if (!parsed.full) return '';
    if (parsed.thinkingLevel && isTaskModeActive()) {
      return parsed.baseModel;
    }
    return parsed.full;
  }

  function escapeRegex(s) {
    return String(s || '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  }

  function matchesModelToken(text, token) {
    const cleanTok = String(token || '').trim();
    if (!cleanTok) return false;
    const escaped = escapeRegex(cleanTok);
    const startsAscii = /^[A-Za-z0-9]/.test(cleanTok);
    const endsAscii = /[A-Za-z0-9]$/.test(cleanTok);
    const left = startsAscii ? '(?:^|[^A-Za-z0-9])' : '';
    const right = endsAscii ? '(?:$|[^A-Za-z0-9])' : '';
    return new RegExp(`${left}${escaped}${right}`, 'i').test(String(text || ''));
  }

  function matchesModelName(text, target) {
    const cleanText = String(text || '').replace(/\s+/g, ' ').trim();
    const cleanTarget = String(target || '').replace(/\s+/g, ' ').trim();
    if (!cleanText || !cleanTarget) return false;
    const parsed = parseModelTarget(cleanTarget);
    if (!parsed.full) return false;
    if (!matchesModelToken(cleanText, parsed.baseModel)) return false;
    if (parsed.levelAliases.length > 0) {
      return parsed.levelAliases.some((alias) => matchesModelToken(cleanText, alias));
    }
    return true;
  }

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
        el.hidden
        || el.getAttribute('aria-hidden') === 'true'
        || el.getAttribute('role') === 'img'
        || tag === 'MAT-ICON'
        || tag === 'SVG'
        || tag === 'STYLE'
        || tag === 'SCRIPT'
        || (cls && ICON_CLASS_RE.test(cls))
      ) {
        return;
      }
      let isBlock = BLOCK_LINE_TAGS.has(tag);
      try {
        const st = window.getComputedStyle(el);
        if (st && (st.display === 'none' || st.visibility === 'hidden')) return;
        const disp = String((st && st.display) || '').toLowerCase();
        if (/^(?:block|flex|grid|list-item|table|table-row|flow-root)$/.test(disp)) {
          isBlock = true;
        }
      } catch {}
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
    const descFirstLineRe = /(?:^|[^a-z0-9])(?:fast|thinking|pro|flash|ultra|2\.5|3\.0|3\.1|4\.0)(?:$|[^a-z0-9])|(?:快速|思考|推理)/i;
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
        if (!isVisible(item) || isDisabled(item)) continue;
        const dtid = String(item.getAttribute('data-test-id') || '').toLowerCase();
        const modeId = String(item.getAttribute('data-mode-id') || '').toLowerCase();
        if (dtid.includes('upsell') || modeId.includes('upsell')) continue;

        const lines = getCleanMenuLines(item);
        const firstLine = lines[0] || '';
        const sublabelEl = item.querySelector && item.querySelector('.sublabel');
        const subLine = sublabelEl ? getCleanMenuLines(sublabelEl).join(' ').trim() : (lines[1] || '');
        const txt = lines.length > 0 ? lines.join(' ') : getCleanButtonText(item);
        const aria = String(item.getAttribute('aria-label') || '').trim();
        const combined = `${txt} ${aria}`.trim();
        if (!combined || MODEL_UPGRADE_RE.test(combined)) continue;

        const isShortModelSublabel = Boolean(subLine)
          && subLine.length <= 28
          && !/[。！？!?]|\.(?:\s|$)/.test(subLine)
          && !descFirstLineRe.test(firstLine);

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

  function inspectOpenModelMenuForTaskFallback(baseModel) {
    const selectors = [
      'gem-menu gem-menu-item',
      'gem-menu [role="menuitemradio"]',
      'gem-menu [role="menuitem"]',
      '.cdk-overlay-container [role="menuitemradio"]',
      '.cdk-overlay-container [role="menuitem"]',
    ];
    const seen = new Set();
    let visibleModelCount = 0;
    let hasThinkingSubmenu = false;
    let hasQuotaHint = false;
    for (const sel of selectors) {
      for (const item of document.querySelectorAll(sel)) {
        if (!item || seen.has(item)) continue;
        seen.add(item);
        if (!isVisible(item)) continue;
        const val = String(item.getAttribute('value') || '').trim().toLowerCase();
        const txt = getCleanMenuLines(item).join(' ') || getCleanButtonText(item) || String(item.getAttribute('aria-label') || '');
        if (val === 'thinking_level' || /(?:思考等级|thinking\s*level)/i.test(txt)) {
          hasThinkingSubmenu = true;
          continue;
        }
        const disabled = isDisabled(item);
        if (disabled && MODEL_QUOTA_HINT_RE.test(txt)) {
          hasQuotaHint = true;
          continue;
        }
        const dtid = String(item.getAttribute('data-test-id') || '').toLowerCase();
        const modeId = String(item.getAttribute('data-mode-id') || '').toLowerCase();
        if (dtid.includes('upsell') || modeId.includes('upsell') || MODEL_UPGRADE_RE.test(txt)) continue;
        if (!disabled) visibleModelCount += 1;
      }
    }
    const baseItem = findModelMenuOption(baseModel);
    const baseSelected = Boolean(
      baseItem
      && (baseItem.getAttribute('aria-checked') === 'true'
        || baseItem.getAttribute('aria-selected') === 'true'
        || baseItem.classList.contains('selected'))
    );
    return { visibleModelCount, hasThinkingSubmenu, hasQuotaHint, baseSelected };
  }

  async function closeOpenOverlaysEscape(picker = null) {
    const targets = [];
    for (const sel of ['gem-menu', '[role="menu"]', '.cdk-overlay-pane']) {
      for (const el of document.querySelectorAll(sel)) {
        if (isVisible(el)) targets.push(el);
      }
    }
    const active = document.activeElement && document.activeElement !== document.body
      ? document.activeElement
      : (document.body || document);
    targets.push(active);
    for (const targetEl of targets) {
      for (const type of ['keydown', 'keyup']) {
        try {
          targetEl.dispatchEvent(new KeyboardEvent(type, {
            key: 'Escape',
            code: 'Escape',
            keyCode: 27,
            which: 27,
            bubbles: true,
            cancelable: true,
          }));
        } catch {}
      }
    }
    for (const bd of document.querySelectorAll('.cdk-overlay-backdrop')) {
      if (isVisible(bd)) {
        try {
          bd.click();
        } catch {}
      }
    }
    await new Promise((r) => setTimeout(r, 120));
    const stillOpen = Array.from(document.querySelectorAll('gem-menu, [role="menu"]')).some((el) => isVisible(el));
    if (stillOpen && picker && isVisible(picker)) {
      try {
        picker.click();
      } catch {}
    }
  }

  function unwrapPickerButton(el) {
    if (!el) return null;
    if ((el.tagName || '').toUpperCase() === 'BUTTON') return el;
    if (el.querySelectorAll) {
      const innerBtns = el.querySelectorAll('button');
      if (innerBtns.length > 0) {
        for (const inner of innerBtns) {
          if (isVisible(inner) && !isDisabled(inner)) return inner;
        }
        return null;
      }
    }
    return el;
  }

  function findModelPickerButton() {
    for (const el of document.querySelectorAll(MODEL_PICKER_SEL)) {
      if (floatingBarHost && floatingBarHost.contains(el)) continue;
      if (el.closest && el.closest('model-response, user-query, nav, aside, mat-dialog-container, [role="dialog"]')) continue;
      if (!isVisible(el) || isDisabled(el)) continue;
      const resolved = unwrapPickerButton(el);
      if (resolved) return resolved;
    }
    const baseTarget = parseModelTarget(cachedSettings.modelLockTarget).baseModel;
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
        if (!btn || (floatingBarHost && floatingBarHost.contains(btn))) continue;
        if (!isVisible(btn) || isDisabled(btn)) continue;
        if (
          btn.closest
          && btn.closest(
            'model-response, user-query, nav, aside, mat-dialog-container, [role="dialog"], '
            + '[data-test-id*="conversation" i], [data-test-id*="chat-title" i], [data-test-id*="account" i]'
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
        if (
          /(gemini|pro|flash|thinking|思考|模型|mode)/i.test(combined)
          || (baseTarget && matchesModelName(combined, baseTarget))
          || Boolean(btn.closest && btn.closest('input-area-v2, input-container, bard-mode-switcher'))
        ) {
          return btn;
        }
      }
    }
    for (const btn of collectVisibleButtons(document)) {
      if (isDisabled(btn)) continue;
      if (btn.closest && btn.closest('model-response, user-query, nav, aside, mat-dialog-container, [role="dialog"]')) continue;
      const lbl = getCleanButtonText(btn);
      if (!lbl || lbl.length > 48 || MODEL_PICKER_FORBIDDEN_RE.test(lbl)) continue;
      if (/(gemini|pro|flash|thinking|思考|模型)/i.test(lbl)) return btn;
    }
    return null;
  }

  function getCurrentModelPickerLabel() {
    const picker = findModelPickerButton();
    if (!picker) return '';
    return `${getCleanButtonText(picker)} ${picker.getAttribute('aria-label') || ''}`.trim();
  }

  function isCurrentModelLocked(rawTarget = cachedSettings.modelLockTarget) {
    if (!cachedSettings.modelLockEnabled || !rawTarget) return true;
    const effectiveTarget = getEffectiveModelLockTarget(rawTarget);
    if (!effectiveTarget) return true;
    const label = getCurrentModelPickerLabel();
    return Boolean(label && matchesModelName(label, effectiveTarget));
  }

  function isModelHydratingGrace(status) {
    if (status === 'no_picker') return !pageLoadCompleteAt || (Date.now() - pageLoadCompleteAt < 20_000);
    return status === 'option_not_found' && (!pageLoadCompleteAt || (Date.now() - pageLoadCompleteAt < 20_000));
  }

  async function ensureLockedModel(targetRaw = cachedSettings.modelLockTarget) {
    const parsed = parseModelTarget(targetRaw);
    if (!parsed.full) return { ok: true, status: 'skipped' };
    if (inFlightModelLock) return inFlightModelLock;

    inFlightModelLock = (async () => {
      const inTask = isTaskModeActive();
      const effectiveFull = inTask ? parsed.baseModel : parsed.full;
      const levelAliases = inTask ? [] : parsed.levelAliases;

      const picker = findModelPickerButton();
      if (!picker) return { ok: false, status: 'no_picker', target: effectiveFull };

      const curLabel = getCurrentModelPickerLabel();
      if (matchesModelName(curLabel, effectiveFull)) {
        return { ok: true, status: 'already_selected', label: curLabel };
      }

      clickPointerElement(picker);
      await new Promise((r) => setTimeout(r, 300));

      const direct = findModelMenuOption(effectiveFull);
      if (direct) {
        clickPointerElement(direct);
        await new Promise((r) => setTimeout(r, 250));
        await closeOpenOverlaysEscape(picker);
        const afterDirect = getCurrentModelPickerLabel();
        if (matchesModelName(afterDirect, effectiveFull)) {
          return { ok: true, status: 'selected', label: afterDirect };
        }
        return { ok: false, status: 'switch_unconfirmed', label: afterDirect, target: effectiveFull };
      }

      const baseOpt = findModelMenuOption(parsed.baseModel);
      if (!baseOpt) {
        await closeOpenOverlaysEscape(picker);
        return { ok: false, status: 'option_not_found', target: effectiveFull };
      }
      clickPointerElement(baseOpt);
      await new Promise((r) => setTimeout(r, 320));

      if (levelAliases.length === 0) {
        await closeOpenOverlaysEscape(picker);
        const afterBase = getCurrentModelPickerLabel();
        if (matchesModelName(afterBase, parsed.baseModel)) {
          return { ok: true, status: 'selected', label: afterBase };
        }
        return { ok: false, status: 'switch_unconfirmed', label: afterBase, target: effectiveFull };
      }

      const stillOpen = Array.from(
        document.querySelectorAll('.cdk-overlay-container [role="menuitem"], .cdk-overlay-container [role="menuitemradio"], gem-menu-item')
      ).some((el) => isVisible(el));
      if (!stillOpen) {
        clickPointerElement(picker);
        await new Promise((r) => setTimeout(r, 280));
      }

      let trigger = document.querySelector('gem-menu-item[value="thinking_level"]');
      if (!trigger || !isVisible(trigger)) {
        trigger = findModelMenuOption(['思考等级', 'Thinking level']);
      }
      if (!trigger) {
        const menuInfo = inspectOpenModelMenuForTaskFallback(parsed.baseModel);
        await closeOpenOverlaysEscape(picker);
        const after = getCurrentModelPickerLabel();
        const pageMode = detectGeminiPageMode();
        if (
          matchesModelName(after, parsed.baseModel)
          && !menuInfo.hasQuotaHint
          && !menuInfo.hasThinkingSubmenu
          && pageMode !== 'chat'
        ) {
          inferredTaskModeRoute = window.location.pathname;
          updateFloatingBarUI();
          return { ok: true, status: 'base_fallback', label: after };
        }
        return {
          ok: false,
          status: menuInfo.hasQuotaHint ? 'quota_limited' : 'thinking_submenu_not_found',
          label: after,
          target: effectiveFull,
        };
      }

      trigger.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true }));
      clickPointerElement(trigger);
      await new Promise((r) => setTimeout(r, 240));

      const lvlOpt = findModelMenuOption(levelAliases);
      if (lvlOpt) {
        clickPointerElement(lvlOpt);
        await new Promise((r) => setTimeout(r, 220));
        await closeOpenOverlaysEscape(picker);
        const afterLvl = getCurrentModelPickerLabel();
        if (matchesModelName(afterLvl, effectiveFull)) {
          return { ok: true, status: 'selected', label: afterLvl };
        }
        return { ok: false, status: 'switch_unconfirmed', label: afterLvl, target: effectiveFull };
      }

      await closeOpenOverlaysEscape(picker);
      return { ok: false, status: 'thinking_level_not_found', target: effectiveFull };
    })().finally(() => {
      inFlightModelLock = null;
    });

    return inFlightModelLock;
  }

  async function maybePassiveModelLock() {
    if (!settingsLoaded || !cachedSettings.enabled || !cachedSettings.modelLockEnabled) return;
    if (!cachedSettings.modelLockTarget || document.hidden || inFlightModelLock || isAutoMentionSending) return;
    const now = Date.now();
    if (now - lastPassiveLockAt < 4000) return;
    if (isPageGenerating()) return;
    const composer = findVisibleComposer();
    if (composer && document.activeElement && (document.activeElement === composer || composer.contains(document.activeElement))) {
      return;
    }
    if (isCurrentModelLocked(cachedSettings.modelLockTarget)) {
      resetPassiveModelLockBackoff();
      return;
    }
    const key = `${window.location.pathname}|${getEffectiveModelLockTarget(cachedSettings.modelLockTarget)}`;
    if (passiveNotFoundKey === key && passiveNotFoundCount >= 3) return;
    lastPassiveLockAt = now;
    const res = await ensureLockedModel(cachedSettings.modelLockTarget);
    if (res.ok) {
      resetPassiveModelLockBackoff();
    } else if (!isModelHydratingGrace(res.status)) {
      if (passiveNotFoundKey !== key) {
        passiveNotFoundKey = key;
        passiveNotFoundCount = 1;
      } else {
        passiveNotFoundCount += 1;
      }
    }
  }

  async function waitForEnabledSendButton(timeoutMs = 600) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const sendBtn = collectVisibleButtons(document).find(
        (b) => !isDisabled(b) && isSendButton(b)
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
    const chipSelectors = ['[data-mention]', '[data-extension]', '.mention', 'span[contenteditable="false"]', 'button[aria-label]'];
    for (const sel of chipSelectors) {
      for (const n of composer.querySelectorAll(sel)) {
        const txt = (n.innerText || n.textContent || n.getAttribute('aria-label') || '').trim().toLowerCase();
        if (txt.includes(target)) return true;
      }
    }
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
      // Chip-safe fallback: never overwrite composer.textContent (which destroys existing mention chips)
      const textNode = document.createTextNode(text);
      const sel = window.getSelection();
      if (sel && sel.rangeCount > 0 && composer.contains(sel.getRangeAt(0).commonAncestorContainer)) {
        const range = sel.getRangeAt(0);
        range.deleteContents();
        range.insertNode(textNode);
        range.setStartAfter(textNode);
        range.collapse(true);
        sel.removeAllRanges();
        sel.addRange(range);
      } else {
        const target = composer.querySelector('p:last-of-type') || composer;
        target.appendChild(textNode);
        if (sel) {
          const range = document.createRange();
          range.setStartAfter(textNode);
          range.collapse(true);
          sel.removeAllRanges();
          sel.addRange(range);
        }
      }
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

  async function autoAttachMentionAndSend(composer, mentionName = cachedSettings.mentionName, { attachMention = true } = {}) {
    const cleanMention = String(mentionName || '').trim();
    if (!composer || isAutoMentionSending) return false;
    if (attachMention && !cleanMention) return false;
    isAutoMentionSending = true;
    try {
      if (cachedSettings.modelLockEnabled && cachedSettings.modelLockTarget) {
        const ml = await ensureLockedModel(cachedSettings.modelLockTarget);
        if (!ml.ok) {
          flashLockButton(`锁模型失败(${ml.status})`);
          return false;
        }
      }
      if (attachMention) {
        moveCaretToEnd(composer);
        const curText = getComposerText(composer);
        const prefix = curText && !/\s$/.test(curText) ? ' ' : '';
        insertTextAtCaret(composer, `${prefix}@${cleanMention}`);

        const picked = await pickMentionFromMenu(cleanMention, document.hidden ? 3500 : 1800);
        await new Promise((r) => setTimeout(r, picked ? 200 : 120));
      }

      if (cachedSettings.modelLockEnabled && cachedSettings.modelLockTarget && !isCurrentModelLocked(cachedSettings.modelLockTarget)) {
        const recheck = await ensureLockedModel(cachedSettings.modelLockTarget);
        if (!recheck.ok) {
          flashLockButton('锁模型漂移已拦截');
          return false;
        }
      }

      const sendBtn = await waitForEnabledSendButton(1000);
      if (sendBtn) {
        sendBtn.click();
        notifyResetBackoff();
        return true;
      }
      composer.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true }));
      notifyResetBackoff();
      return true;
    } finally {
      isAutoMentionSending = false;
    }
  }

  async function submitResumePrompt(promptText, lockModel = '') {
    if (isAutoMentionSending) return false;
    isAutoMentionSending = true;
    try {
      const composer = findVisibleComposer();
      if (!composer) return false;

      if (lockModel) {
        const ml = await ensureLockedModel(lockModel);
        if (!ml.ok) {
          flashLockButton(`续接锁模型失败(${ml.status})`);
          return false;
        }
      }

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

      if (lockModel && !isCurrentModelLocked(lockModel)) {
        const recheck = await ensureLockedModel(lockModel);
        if (!recheck.ok) {
          flashLockButton('续接前模型漂移已拦截');
          return false;
        }
      }

      const sendBtn = await waitForEnabledSendButton(600);
      if (sendBtn) {
        sendBtn.click();
        return true;
      }

      composer.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true }));
      await new Promise((r) => setTimeout(r, 150));
      const after = inspectPage({ advanceStability: false });
      return !after.hasDraft || after.generating;
    } finally {
      isAutoMentionSending = false;
    }
  }

  // --- Compact Shadow DOM Floating Control Bar (safe DOM nodes only) ---
  function saveSettingPatch(patch) {
    cachedSettings = { ...cachedSettings, ...patch };
    updateFloatingBarUI();
    if (RUNNING_IN_EXTENSION && chrome.runtime?.sendMessage) {
      chrome.runtime.sendMessage({ type: 'MCP_PATCH_SETTINGS', patch }).catch(() => {});
    } else if (RUNNING_IN_EXTENSION && chrome.storage?.local) {
      chrome.storage.local.set({ settings: cachedSettings }).catch(() => {});
    }
  }

  function renderFloatingBar() {
    if (!document.body) return null;
    if (!cachedSettings.showFloatingBar) {
      if (floatingBarHost) {
        floatingBarHost.remove();
        floatingBarHost = null;
        floatingButtons = null;
      }
      return null;
    }
    if (floatingBarHost && document.body.contains(floatingBarHost)) {
      updateFloatingBarUI();
      return floatingBarHost;
    }

    const host = document.createElement('div');
    host.id = 'web-ai-local-mcp-floating-host';
    host.style.cssText = 'position:fixed;right:14px;bottom:14px;z-index:2147483000;pointer-events:auto;';
    const shadow = host.attachShadow({ mode: 'open' });

    const style = document.createElement('style');
    style.textContent = [
      '.bar{display:flex;gap:5px;align-items:center;padding:4px 6px;border-radius:999px;background:rgba(17,24,39,0.88);backdrop-filter:blur(8px);box-shadow:0 4px 14px rgba(0,0,0,0.22);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;font-size:11px;color:#f9fafb;}',
      'button{border:none;border-radius:999px;padding:3px 8px;font-size:11px;line-height:1.3;cursor:pointer;background:rgba(255,255,255,0.12);color:#e5e7eb;transition:background .15s;}',
      'button:hover{background:rgba(255,255,255,0.22);}',
      'button.on{background:#0284c7;color:#ffffff;}',
      'button.warn{background:#d97706;color:#ffffff;font-weight:600;}',
      'button.ok{background:#059669;color:#ffffff;font-weight:600;}',
    ].join('');
    shadow.appendChild(style);

    const bar = document.createElement('div');
    bar.className = 'bar';

    const mkBtn = (label, onClick) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.textContent = label;
      b.addEventListener('mousedown', (e) => e.preventDefault());
      b.addEventListener('click', (e) => onClick(e));
      bar.appendChild(b);
      return b;
    };

    const btnHandoff = mkBtn('换新窗', (e) => {
      if (RUNNING_IN_EXTENSION) {
        chrome.runtime.sendMessage({
          type: 'MCP_HANDOFF_NEW_WINDOW',
          title: document.title || '',
          inPlace: Boolean(e.shiftKey),
        }).catch(() => {});
      }
    });
    const btnLock = mkBtn('锁模型', (e) => {
      if (e.shiftKey) {
        const val = window.prompt('输入要锁定的模型（例如 Pro 高 / Flash / Auto）：', cachedSettings.modelLockTarget || 'Pro 高');
        if (val !== null && val.trim()) {
          saveSettingPatch({ modelLockEnabled: true, modelLockTarget: val.trim(), modelLockUserCustomized: true });
        }
        return;
      }
      saveSettingPatch({ modelLockEnabled: !cachedSettings.modelLockEnabled });
    });
    const btnApprove = mkBtn('自动允许', (e) => {
      if (e.shiftKey) {
        autoApproveCount = 0;
        flashApproveButton('允许计数已清零', 1800);
        return;
      }
      saveSettingPatch({ autoApprove: !cachedSettings.autoApprove });
    });
    const btnMention = mkBtn('自动@', () => {
      saveSettingPatch({ autoMention: !cachedSettings.autoMention });
    });
    const btnResume = mkBtn('续接', (e) => {
      if (e.shiftKey) {
        notifyResetBackoff();
        flashResumeButton('续接退避已重置', 1800);
        return;
      }
      if (bridgeState.headlessPhase === 'completed') {
        window.location.reload();
        return;
      }
      saveSettingPatch({ autoResume: !cachedSettings.autoResume });
    });

    shadow.appendChild(bar);
    document.body.appendChild(host);
    floatingBarHost = host;
    floatingButtons = { btnHandoff, btnLock, btnApprove, btnMention, btnResume };
    updateFloatingBarUI();
    return host;
  }

  function updateFloatingBarUI(flashNote = '') {
    if (!floatingButtons) return;
    const { btnHandoff, btnLock, btnApprove, btnMention, btnResume } = floatingButtons;

    btnHandoff.textContent = bridgeState.handoffRecommended ? '换新窗·防压缩' : '换新窗';
    btnHandoff.className = bridgeState.handoffRecommended ? 'warn' : '';
    btnHandoff.title = bridgeState.handoffSessionKb
      ? `当前会话约 ${bridgeState.handoffSessionKb} KB（点击新开窗口，Shift+点击当前页切换）`
      : '一键换新窗并预填接力提示（Shift+点击当前页切换）';

    const rawLockTarget = cachedSettings.modelLockTarget || 'Pro 高';
    const effectiveLockTarget = getEffectiveModelLockTarget(rawLockTarget) || rawLockTarget;
    const inTaskMode = isTaskModeActive();
    const taskModeTag = inTaskMode && effectiveLockTarget !== rawLockTarget ? '·任务' : '';
    if (lockFlashNote) {
      btnLock.textContent = lockFlashNote;
      btnLock.className = 'warn';
    } else {
      btnLock.textContent = cachedSettings.modelLockEnabled
        ? `锁:${effectiveLockTarget}${taskModeTag}`
        : '锁模型:关';
      btnLock.className = cachedSettings.modelLockEnabled ? 'on' : '';
    }
    btnLock.title = inTaskMode
      ? `任务模式自动降级为 ${effectiveLockTarget}（对话模式将锁 ${rawLockTarget}）；点击开关，Shift+点击自定义`
      : '点击开关模型锁定，Shift+点击自定义目标模型';

    const effectiveApproveFlash = flashNote || approveFlashNote;
    btnApprove.textContent = effectiveApproveFlash
      ? effectiveApproveFlash
      : `允许${autoApproveCount > 0 ? `(${autoApproveCount})` : ''}`;
    btnApprove.className = cachedSettings.autoApprove ? 'on' : '';
    btnApprove.title = '点击开关自动允许，Shift+点击重置计数';

    btnMention.textContent = '自动@';
    btnMention.className = cachedSettings.autoMention ? 'on' : '';

    const headlessCountTag = bridgeState.headlessResumeCount > 0 ? `(${bridgeState.headlessResumeCount})` : '';
    if (resumeFlashNote) {
      btnResume.textContent = resumeFlashNote;
      btnResume.className = 'ok';
    } else if (bridgeState.headlessPhase === 'running') {
      btnResume.textContent = '无头处理中 · 勿手发';
      btnResume.className = 'warn';
    } else if (bridgeState.headlessPhase === 'completed') {
      btnResume.textContent = `无头已完成${headlessCountTag} · 点此刷新`;
      btnResume.className = 'ok';
    } else if (bridgeState.delegateManaged) {
      btnResume.textContent = '委派托管中';
      btnResume.className = 'on';
    } else {
      btnResume.textContent = cachedSettings.autoResume
        ? (cachedSettings.headlessFallback ? `续接+无头${headlessCountTag}` : '续接')
        : '续接:关';
      btnResume.className = cachedSettings.autoResume ? 'on' : '';
    }
    btnResume.title = '点击开关自动续接，Shift+点击重置退避计数';
  }

  async function tryConsumePendingHandoff() {
    if (!RUNNING_IN_EXTENSION) return;
    if (!/^\/(?:u\/\d+\/)?app\/?$/.test(window.location.pathname)) return;
    const resp = await chrome.runtime.sendMessage({ type: 'MCP_CONSUME_HANDOFF' }).catch(() => null);
    const pending = resp?.pending;
    if (!pending || !pending.prompt) return;

    const deadline = Date.now() + 8000;
    while (Date.now() < deadline) {
      const composer = findVisibleComposer();
      if (composer) {
        if (getComposerText(composer).length > 0) return;
        insertTextAtCaret(composer, String(pending.prompt));
        composer.focus();
        return;
      }
      await new Promise((r) => setTimeout(r, 250));
    }
  }

  window.__MCP_MV3_DOM__ = {
    tryClickApproveButton,
    inspectPage,
    submitResumePrompt,
    autoAttachMentionAndSend,
    insertTextAtCaret,
    hasMentionChip,
    hasStandaloneSentinel,
    detectGeminiPageMode,
    isTaskModeActive,
    getEffectiveModelLockTarget,
    matchesModelName,
    getCleanMenuLines,
    findModelMenuOption,
    inspectOpenModelMenuForTaskFallback,
    detectCurrentGoogleEmail,
    isCurrentModelLocked,
    hasPageLoadingIndicator,
    isPageReadyForAutoResume,
    ensureLockedModel,
    renderFloatingBar,
    updateFloatingBarUI,
    flashLockButton,
    flashResumeButton,
    isPageGenerating,
    findVisibleComposer,
    isSendButton,
  };

  function shouldInterceptManualSend(composer) {
    const mention = String(cachedSettings.mentionName || '').trim();
    const needsMention = Boolean(
      cachedSettings.autoMention
      && mention
      && !isMentionMenuOpen(mention)
      && !hasMentionChip(composer, mention)
    );
    const needsModelLock = Boolean(
      cachedSettings.modelLockEnabled
      && cachedSettings.modelLockTarget
      && !isCurrentModelLocked(cachedSettings.modelLockTarget)
    );
    return { needsMention, needsModelLock, mention };
  }

  // Auto-attach @Web AI Local MCP + Model Lock on manual Enter or Send button click (decoupled)
  document.addEventListener(
    'keydown',
    (ev) => {
      if (!ev.isTrusted || !settingsLoaded || !cachedSettings.enabled) return;
      if (ev.key !== 'Enter' || ev.shiftKey || ev.ctrlKey || ev.metaKey || ev.altKey) return;
      if (ev.isComposing || ev.keyCode === 229) return;
      const composer = findVisibleComposer();
      const path = typeof ev.composedPath === 'function' ? ev.composedPath() : [];
      if (!composer || (!composer.contains(ev.target) && !path.includes(composer))) return;
      if (isAutoMentionSending) {
        ev.preventDefault();
        ev.stopImmediatePropagation();
        return;
      }
      if (isPageGenerating()) return;
      if (getComposerText(composer).length === 0) return;

      const { needsMention, needsModelLock, mention } = shouldInterceptManualSend(composer);
      if (!needsMention && !needsModelLock) {
        notifyResetBackoff();
        return;
      }

      ev.preventDefault();
      ev.stopImmediatePropagation();
      autoAttachMentionAndSend(composer, mention, { attachMention: needsMention }).catch((err) => {
        console.warn('[MCP MV3] autoAttachMentionAndSend failed:', err);
      });
    },
    true
  );

  document.addEventListener(
    'click',
    (ev) => {
      if (!ev.isTrusted || !settingsLoaded || !cachedSettings.enabled) return;
      const path = typeof ev.composedPath === 'function' ? ev.composedPath() : [];
      let btn = path.find((n) => n && n.nodeType === 1 && n.matches && n.matches('button, [role="button"]')) || null;
      if (!btn && ev.target && ev.target.closest) {
        btn = ev.target.closest('button, [role="button"]');
      }
      if (!btn || !isVisible(btn) || isDisabled(btn)) return;
      if (!isSendButton(btn)) return;
      const composer = findVisibleComposer();
      if (!composer) return;
      if (isAutoMentionSending) {
        ev.preventDefault();
        ev.stopImmediatePropagation();
        return;
      }
      if (isPageGenerating()) return;
      if (getComposerText(composer).length === 0) return;

      const { needsMention, needsModelLock, mention } = shouldInterceptManualSend(composer);
      if (!needsMention && !needsModelLock) {
        notifyResetBackoff();
        return;
      }

      ev.preventDefault();
      ev.stopImmediatePropagation();
      autoAttachMentionAndSend(composer, mention, { attachMention: needsMention }).catch((err) => {
        console.warn('[MCP MV3] autoAttachMentionAndSend failed:', err);
      });
    },
    true
  );

  // Sync tab visibility / pagehide / blur (2.5s debounce) with local bridge
  document.addEventListener('visibilitychange', () => {
    if (blurSyncTimer) {
      clearTimeout(blurSyncTimer);
      blurSyncTimer = null;
    }
    sendPageSyncToBackground({ foregroundVisible: !document.hidden });
  });
  window.addEventListener('pagehide', () => {
    sendPageSyncToBackground({ foregroundVisible: false });
  });
  window.addEventListener('blur', () => {
    if (blurSyncTimer) clearTimeout(blurSyncTimer);
    blurSyncTimer = setTimeout(() => {
      blurSyncTimer = null;
      if (document.hidden) {
        sendPageSyncToBackground({ foregroundVisible: false });
      }
    }, 2500);
  });

  function teardownOrphaned() {
    clearInterval(foregroundPollId);
    if (observerTimer) {
      clearTimeout(observerTimer);
      observerTimer = null;
    }
    if (typeof observer !== 'undefined' && observer) {
      try { observer.disconnect(); } catch {}
    }
  }

  // Fast 1.5s foreground polling loop (supplements 30s chrome.alarms)
  const foregroundPollId = setInterval(() => {
    if (!isExtensionAlive()) {
      teardownOrphaned();
      return;
    }
    if (!settingsLoaded || !cachedSettings.enabled || document.hidden) return;
    syncRouteState();
    const observedMode = `${detectGeminiPageMode()}:${window.location.pathname}`;
    if (observedMode !== lastObservedPageMode) {
      lastObservedPageMode = observedMode;
      updateFloatingBarUI();
    }
    if (cachedSettings.autoApprove) {
      tryClickApproveButton(cachedSettings.mentionName);
    }
    if (cachedSettings.modelLockEnabled) {
      maybePassiveModelLock().catch(() => {});
    }
    if (RUNNING_IN_EXTENSION && cachedSettings.autoResume) {
      const snap = inspectPage();
      const now = Date.now();
      if (
        snap.pageReady
        && snap.hasSentinel
        && !snap.initialSentinelSuppressed
        && snap.sentinelStable
        && !snap.generating
        && !snap.hasDraft
        && !snap.needsLogin
        && now - lastForegroundTickSentAt >= 3000
      ) {
        lastForegroundTickSentAt = now;
        chrome.runtime.sendMessage({ type: 'MCP_FOREGROUND_TICK' }).catch(() => {});
      }
    }
  }, FOREGROUND_POLL_MS);

  let observerTimer = null;
  const observer = new MutationObserver(() => {
    if (!isExtensionAlive()) {
      observer.disconnect();
      return;
    }
    if (!settingsLoaded || !cachedSettings.enabled) return;
    if (observerTimer) return;
    observerTimer = setTimeout(() => {
      observerTimer = null;
      if (!isExtensionAlive()) {
        observer.disconnect();
        return;
      }
      const observedMode = `${detectGeminiPageMode()}:${window.location.pathname}`;
      if (observedMode !== lastObservedPageMode) {
        lastObservedPageMode = observedMode;
        updateFloatingBarUI();
      }
      if (cachedSettings.enabled && cachedSettings.autoApprove) {
        tryClickApproveButton(cachedSettings.mentionName);
      }
    }, 300);
  });

  if (typeof chrome !== 'undefined' && chrome.storage?.local) {
    chrome.storage.local.get('settings').then(({ settings }) => {
      if (settings && typeof settings === 'object') {
        cachedSettings = { ...cachedSettings, autoMention: true, ...settings };
      } else {
        cachedSettings = {
          ...cachedSettings,
          enabled: true,
          autoApprove: true,
          autoResume: true,
          autoMention: true,
          modelLockEnabled: true,
          headlessFallback: true,
          showFloatingBar: true,
        };
      }
      settingsLoaded = true;
      renderFloatingBar();
      tryConsumePendingHandoff().catch(() => {});
      chrome.runtime.sendMessage({ type: 'MCP_GET_BRIDGE_STATE' }).then((res) => {
        if (res?.bridgeState) {
          bridgeState = { ...bridgeState, ...res.bridgeState };
          updateFloatingBarUI();
        }
      }).catch(() => {});
    }).catch((err) => {
      console.warn('[MCP MV3] Failed to load settings:', err);
    });

    chrome.storage.onChanged?.addListener((changes, area) => {
      if (area === 'local' && changes.settings?.newValue) {
        cachedSettings = { ...cachedSettings, ...changes.settings.newValue };
        settingsLoaded = true;
        renderFloatingBar();
      }
    });
  }

  if (document.body) {
    observer.observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ['aria-pressed', 'aria-selected', 'aria-checked'],
    });
  }

  if (typeof chrome !== 'undefined' && chrome.runtime?.onMessage) {
    chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
      if (sender && sender.id && sender.id !== chrome.runtime.id) return false;
      if (!msg || typeof msg !== 'object') return false;

      if (msg.type === 'MCP_BRIDGE_STATE' && msg.bridgeState) {
        bridgeState = { ...bridgeState, ...msg.bridgeState };
        updateFloatingBarUI();
        sendResponse({ ok: true });
        return false;
      }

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
        const lockModel = String(msg.lockModel || '').trim();
        if (!promptText) {
          sendResponse({ ok: false, reason: 'empty_prompt' });
          return false;
        }
        const snap = inspectPage({ advanceStability: false });
        if (
          snap.hasDraft
          || snap.generating
          || snap.needsLogin
          || !snap.composerFound
          || !snap.hasSentinel
          || !snap.pageReady
          || snap.initialSentinelSuppressed
          || !snap.sentinelStable
          || (expectedTurnHash && snap.lastTurnHash !== expectedTurnHash)
        ) {
          sendResponse({ ok: false, reason: 'precondition_changed', state: snap });
          return false;
        }
        submitResumePrompt(promptText, lockModel)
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
