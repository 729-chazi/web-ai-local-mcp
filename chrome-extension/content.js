/**
 * Content script for Web AI Local MCP — Gemini Helper (MV3 v3.0).
 *
 * Safe DOM creation only (no raw HTML injection or dynamic code execution). Full legacy parity:
 * 1. Tiered permission auto-approve (ALWAYS > ONCE > PLAIN) with Shadow DOM
 *    traversal, icon-stripped text extraction, reject-sibling guard, browser
 *    permission blocklist, pointer-event click synthesis, and per-button cooldown.
 * 2. Model lock (`ensureLockedModel`) supporting 2-level thinking submenu
 *    (`Neon 高` / `Pro 高`), Task-mode detection, and pre-send enforcement.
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
  const STOP_BTN_RE = /(stop|cancel|停止|中止)/i;
  const SEND_BTN_RE = /(send|submit|发送|提交)/i;
  const STRONG_MCP_CONTEXT_RE = /(web\s*ai\s*local\s*mcp|local\s*mcp|mcp\s*server|扩展程序|本地工具)/i;
  const TOOL_APPROVAL_CONTEXT_RE = /(web ai local mcp|\bmcp\b|tool call|run tool|allow .* to access|允许.*工具|调用.*工具|外部工具|扩展程序)/i;
  const DANGEROUS_DIALOG_RE = /(delete chat|delete conversation|permanently delete|delete gem|sign out|log out|disconnect|删除对话|删除会话|永久删除|注销|退出登录|取消订阅|delete account)/i;
  const BROWSER_PERM_RE = /(cookie|notification|clipboard|camera|microphone|geolocation|usb|midi|screen\s*share|通知|剪贴板|摄像头|麦克风|位置信息)/i;
  const BLOCKER_PROMPT_RE = /(请先确认|需要你(?:亲自|手动)|人工介入|需要人工|请手动登录|验证码|captcha|2fa|two-factor|please confirm before|need your confirmation|cannot proceed without your)/i;
  const EXPLICIT_RESUME_PROMPT_RE = /(请回复[「"'“]?继续[」"'”]?|回复[「"'“]?继续[」"'”]?以继续|reply\s+["']?continue["']?\s+to\s+resume|please\s+send\s+["']?continue["']?)/i;
  const UNMOUNTED_MCP_RE = /(未挂载|没有挂载|无法调用|需要重新挂载|自动唤醒回合).{0,24}(本地工具|本地\s*mcp|web\s*ai\s*local\s*mcp)|(本地工具|本地\s*mcp|web\s*ai\s*local\s*mcp).{0,24}(未挂载|没有挂载|未连接|无法调用)/i;
  const DIALOG_SEL = '[data-testid="tool-approval"], [role="dialog"], mat-dialog-container, [aria-modal="true"]';
  const MODEL_TURN_SEL = 'model-response, [data-turn-role="model"], [data-testid="model-response"], .model-response-text';
  const MODEL_PICKER_SEL = [
    '[data-test-id="bard-mode-menu-button"]',
    'bard-mode-switcher button',
    '[data-test-id*="model-picker" i] button',
    '[data-test-id*="mode-switcher" i] button',
    'button.input-area-switch',
  ].join(', ');
  const MODEL_PICKER_FORBIDDEN_RE = /(send|submit|upload|attach|mic|voice|record|settings|menu|help|account|发送|提交|上传|附件|语音|设置|菜单)/i;
  const MODEL_UPGRADE_RE = /(upgrade|subscribe|gemini\s+advanced|升级|订阅)/i;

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
    headlessPhase: '',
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

  const RUNNING_IN_EXTENSION = typeof chrome !== 'undefined' && Boolean(chrome.runtime && chrome.runtime.id);

  function isExtensionAlive() {
    if (!RUNNING_IN_EXTENSION) return true;
    try {
      return Boolean(chrome.runtime && chrome.runtime.id);
    } catch {
      return false;
    }
  }

  function isVisible(el, { allowHiddenDoc = false } = {}) {
    if (!el || !(el instanceof Element)) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) {
      return false;
    }
    if (allowHiddenDoc && document.hidden) {
      let cur = el.parentElement;
      while (cur) {
        const ps = window.getComputedStyle(cur);
        if (ps && (ps.display === 'none' || ps.visibility === 'hidden')) return false;
        cur = cur.parentElement;
      }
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
    }
    const txt = (clone.innerText || clone.textContent || '').replace(/\s+/g, ' ').trim();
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

  function findVisibleComposer() {
    const selectors = [
      '[contenteditable="true"][role="textbox"]',
      'rich-textarea [contenteditable="true"]',
      'textarea',
    ];
    for (const sel of selectors) {
      for (const el of document.querySelectorAll(sel)) {
        if (isVisible(el)) return el;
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
    for (const evType of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
      el.dispatchEvent(new MouseEvent(evType, { bubbles: true, cancelable: true, view: window }));
    }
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
        if (!isExplicitTestDlg && !hasRejectSibling && !hasStrongMcp) continue;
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
    updateFloatingBarUI(`已点 ${winner.label}`);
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

  function inspectPage() {
    const url = window.location.href;
    const needsLogin = /accounts\.google\.com/i.test(url);
    const buttons = collectVisibleButtons(document);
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
    const hasSentinel = hasStandaloneSentinel(nonCodeText);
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

  function findModelPickerButton() {
    for (const el of document.querySelectorAll(MODEL_PICKER_SEL)) {
      if (isVisible(el) && !isDisabled(el)) return el;
    }
    for (const btn of collectVisibleButtons(document)) {
      if (isDisabled(btn)) continue;
      const lbl = getCleanButtonText(btn);
      if (!lbl || lbl.length > 40 || MODEL_PICKER_FORBIDDEN_RE.test(lbl)) continue;
      if (/(gemini|pro|flash|neon|thinking|思考|模型)/i.test(lbl)) return btn;
    }
    return null;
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
      if (!picker) return { ok: true, status: 'no_picker' };

      const fullRe = new RegExp(effectiveFull.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'i');
      const baseRe = new RegExp(parsed.baseModel.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'i');
      const curLabel = getCleanButtonText(picker);
      if (fullRe.test(curLabel)) return { ok: true, status: 'already_selected', label: curLabel };

      clickPointerElement(picker);
      await new Promise((r) => setTimeout(r, 300));

      const findOverlayOpt = (re) => {
        const items = document.querySelectorAll('.cdk-overlay-container [role="menuitem"], .cdk-overlay-container [role="option"], .cdk-overlay-container button, gem-menu-item');
        for (const el of items) {
          if (!isVisible(el)) continue;
          const txt = getCleanButtonText(el);
          if (!txt || MODEL_UPGRADE_RE.test(txt)) continue;
          if (re.test(txt)) return el;
        }
        return null;
      };

      const direct = findOverlayOpt(fullRe);
      if (direct) {
        clickPointerElement(direct);
        await new Promise((r) => setTimeout(r, 250));
        return { ok: true, status: 'selected', label: getCleanButtonText(picker) };
      }

      const baseOpt = findOverlayOpt(baseRe);
      if (!baseOpt) {
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
        return { ok: false, status: 'option_not_found', target: effectiveFull };
      }
      clickPointerElement(baseOpt);
      await new Promise((r) => setTimeout(r, 320));

      if (levelAliases.length === 0) {
        return { ok: true, status: 'selected', label: getCleanButtonText(picker) };
      }

      const stillOpen = Boolean(document.querySelector('.cdk-overlay-container [role="menuitem"], gem-menu-item'));
      if (!stillOpen) {
        clickPointerElement(picker);
        await new Promise((r) => setTimeout(r, 280));
      }

      let trigger = document.querySelector('gem-menu-item[value="thinking_level"]');
      if (!trigger || !isVisible(trigger)) {
        trigger = findOverlayOpt(/(思考等级|thinking\s*level)/i);
      }
      if (!trigger) {
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
        const after = getCleanButtonText(picker);
        if (baseRe.test(after)) {
          if (detectGeminiPageMode() !== 'chat') {
            inferredTaskModeRoute = window.location.pathname;
            updateFloatingBarUI();
          }
          return { ok: true, status: 'base_fallback', label: after };
        }
        return { ok: false, status: 'thinking_submenu_not_found', target: effectiveFull };
      }

      trigger.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true }));
      clickPointerElement(trigger);
      await new Promise((r) => setTimeout(r, 240));

      const lvlRe = new RegExp(`(?:^|\\b|\\s)(?:${levelAliases.map((a) => a.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})(?:$|\\b|\\s)`, 'i');
      const lvlOpt = findOverlayOpt(lvlRe);
      if (lvlOpt) {
        clickPointerElement(lvlOpt);
        await new Promise((r) => setTimeout(r, 220));
        return { ok: true, status: 'selected', label: getCleanButtonText(picker) };
      }

      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      return { ok: false, status: 'thinking_level_not_found', target: effectiveFull };
    })().finally(() => {
      inFlightModelLock = null;
    });

    return inFlightModelLock;
  }

  async function waitForEnabledSendButton(timeoutMs = 600) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const sendBtn = collectVisibleButtons(document).find(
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
      if (cachedSettings.modelLockEnabled && cachedSettings.modelLockTarget) {
        const ml = await ensureLockedModel(cachedSettings.modelLockTarget);
        if (!ml.ok && ml.status !== 'no_picker') {
          updateFloatingBarUI(`锁模型失败(${ml.status})`);
          return false;
        }
      }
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

  async function submitResumePrompt(promptText, lockModel = '') {
    const composer = findVisibleComposer();
    if (!composer) return false;

    if (lockModel) {
      const ml = await ensureLockedModel(lockModel);
      if (!ml.ok && ml.status !== 'no_picker') return false;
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

    const sendBtn = await waitForEnabledSendButton(600);
    if (sendBtn) {
      sendBtn.click();
      return true;
    }

    composer.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', bubbles: true }));
    await new Promise((r) => setTimeout(r, 150));
    const after = inspectPage();
    return !after.hasDraft || after.generating;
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
        const val = window.prompt('输入要锁定的模型（例如 Neon 高 / Pro 高 / Auto）：', cachedSettings.modelLockTarget || 'Pro 高');
        if (val !== null && val.trim()) {
          saveSettingPatch({ modelLockEnabled: true, modelLockTarget: val.trim(), modelLockUserCustomized: true });
        }
        return;
      }
      saveSettingPatch({ modelLockEnabled: !cachedSettings.modelLockEnabled });
    });
    const btnApprove = mkBtn('自动允许', () => {
      saveSettingPatch({ autoApprove: !cachedSettings.autoApprove });
    });
    const btnMention = mkBtn('自动@', () => {
      saveSettingPatch({ autoMention: !cachedSettings.autoMention });
    });
    const btnResume = mkBtn('续接', () => {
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
    btnLock.textContent = cachedSettings.modelLockEnabled
      ? `锁:${effectiveLockTarget}${taskModeTag}`
      : '锁模型:关';
    btnLock.className = cachedSettings.modelLockEnabled ? 'on' : '';
    btnLock.title = inTaskMode
      ? `任务模式自动降级为 ${effectiveLockTarget}（对话模式将锁 ${rawLockTarget}）；点击开关，Shift+点击自定义`
      : '点击开关模型锁定，Shift+点击自定义目标模型';

    btnApprove.textContent = flashNote
      ? flashNote
      : `允许${autoApproveCount > 0 ? `(${autoApproveCount})` : ''}`;
    btnApprove.className = cachedSettings.autoApprove ? 'on' : '';

    btnMention.textContent = '自动@';
    btnMention.className = cachedSettings.autoMention ? 'on' : '';

    if (bridgeState.headlessPhase === 'running') {
      btnResume.textContent = '无头处理中 · 勿手发';
      btnResume.className = 'warn';
    } else if (bridgeState.headlessPhase === 'completed') {
      btnResume.textContent = '无头已完成 · 点此刷新';
      btnResume.className = 'ok';
    } else if (bridgeState.delegateManaged) {
      btnResume.textContent = '委派托管中';
      btnResume.className = 'on';
    } else {
      btnResume.textContent = cachedSettings.autoResume
        ? (cachedSettings.headlessFallback ? '续接+无头' : '续接')
        : '续接:关';
      btnResume.className = cachedSettings.autoResume ? 'on' : '';
    }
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
    hasMentionChip,
    hasStandaloneSentinel,
    detectGeminiPageMode,
    isTaskModeActive,
    getEffectiveModelLockTarget,
    ensureLockedModel,
    renderFloatingBar,
    updateFloatingBarUI,
  };

  // Auto-attach @Web AI Local MCP + Model Lock on manual Enter or Send button click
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
      if (collectVisibleButtons(document).some((b) => STOP_BTN_RE.test(getAccessibleLabel(b)))) return;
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
      const btn = ev.target && ev.target.closest ? ev.target.closest('button, [role="button"]') : null;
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
      if (!mention || isMentionMenuOpen(mention)) return;
      if (collectVisibleButtons(document).some((b) => STOP_BTN_RE.test(getAccessibleLabel(b)))) return;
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
