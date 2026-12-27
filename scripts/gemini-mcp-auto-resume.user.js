// ==UserScript==
// @name         Gemini Web MCP 自动续接 (Web AI Local MCP Auto-Resume)
// @namespace    https://github.com/729-chazi/web-ai-local-mcp
// @version      1.7.17
// @description  监听 Gemini 网页端自动唤醒回合末尾的 [NEED_MCP_RESUME] 暗号自动续接，支持普通对话前台短租约直发、前台有草稿时暂停续接防偷发、后台自动移交本机无头 Chrome 守护、无头处理中胶囊持久锁定防撞车、完成后一键刷新查看、长对话防压缩提醒与一键换新窗接力，以及自动附带 @Web AI Local MCP 蓝标、模型锁定（自动继承本机默认配置、对话模式严格锁思考档位、任务模式自动降级锁基础模型防误拦）与 MCP 权限弹窗自动确认。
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
    modelLockUserCustomizedStorageKey: 'web_ai_local_mcp_model_lock_user_customized',
    serverDefaultModelLockStorageKey: 'web_ai_local_mcp_server_default_lock_model',
    modelLockMigratedStorageKey: 'web_ai_local_mcp_model_lock_migrated_v176',
    pendingHandoffStorageKey: 'web_ai_local_mcp_pending_handoff_v1',
    handoffPromptText: '读取接力快照并继续当前任务',
    defaultModelLockTarget: 'Pro 高',
    pageLoadSettleMs: 3500,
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
    if (lowerTarget === 'pro') {
      storedModelLockTarget = CONFIG.defaultModelLockTarget;
      localStorage.setItem(CONFIG.modelLockTargetStorageKey, storedModelLockTarget);
    }
    localStorage.setItem(CONFIG.modelLockMigratedStorageKey, '1');
  }
  let storedServerDefaultModel = (localStorage.getItem(CONFIG.serverDefaultModelLockStorageKey) || '').trim();
  let modelLockUserCustomized =
    localStorage.getItem(CONFIG.modelLockUserCustomizedStorageKey) === '1'
    || (Boolean(storedModelLockTarget) && storedModelLockTarget !== CONFIG.defaultModelLockTarget);
  let modelLockTarget = modelLockUserCustomized
    ? (storedModelLockTarget || CONFIG.defaultModelLockTarget)
    : (storedServerDefaultModel || storedModelLockTarget || CONFIG.defaultModelLockTarget);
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
  let inferredTaskModeRoute = '';
  let lastObservedPageMode = 'unknown';
  let handoffRecommended = false;
  let handoffSessionKb = 0;
  let handoffPrefillRunning = false;
  let handoffFeedbackTimer = null;
  const TAB_INSTANCE_ID = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
  let wasGenerating = false;
  let lastHeadlessSyncPollAt = 0;
  let pageLoadCompleteAt = document.readyState === 'complete' ? Date.now() : 0;
  if (!pageLoadCompleteAt && typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener(
      'load',
      () => {
        if (!pageLoadCompleteAt) pageLoadCompleteAt = Date.now();
      },
      { once: true }
    );
  }
  let mutationTimer = null;
  let blurHandoffTimer = null;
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

  // A fresh acknowledgement from the local bridge decides who can send
  // automatic continuations. An old/missing bridge is not permission to
  // duplicate a running delegate. Scope the cache to this exact route.
  let bridgeOwnership = {
    route: '',
    mode: 'unknown',
    delegateKnown: false,
    pending: false,
    headlessPhase: 'idle',
    headlessResumeCount: 0,
    headlessLastResumedAt: 0,
  };
  let ownershipEpoch = 0;
  let foregroundLease = { route: '', id: '', expiresAt: 0 };
  let headlessSync = {
    route: '',
    phase: 'idle',
    baselineCount: null,
    baselineResumedAt: null,
    lockedFingerprint: '',
    lockedTurnCount: 0,
    sawServerRunning: false,
    markedRunningAt: 0,
  };
  function currentResumeRoute() {
    return location.origin === 'https://gemini.google.com'
      && /^\/(?:u\/\d+\/)?app\/[A-Za-z0-9_-]+(?:\/)?$/.test(location.pathname)
      ? location.origin + location.pathname : '';
  }
  function hasActiveForegroundLease(route = currentResumeRoute()) {
    return Boolean(
      route && route === currentResumeRoute()
      && foregroundLease.route === route
      && foregroundLease.id
      && Date.now() < foregroundLease.expiresAt
    );
  }
  function clearForegroundLease(route = '') {
    if (!route || foregroundLease.route === route) {
      foregroundLease = { route: '', id: '', expiresAt: 0 };
    }
  }
  function resetHeadlessSyncState(route = currentResumeRoute()) {
    headlessSync = {
      route,
      phase: 'idle',
      baselineCount: null,
      baselineResumedAt: null,
      lockedFingerprint: '',
      lockedTurnCount: 0,
      sawServerRunning: false,
      markedRunningAt: 0,
    };
  }
  function markHeadlessRunning(route, fingerprint = '', turnCount = 0) {
    if (!route) return;
    if (headlessSync.route !== route) resetHeadlessSyncState(route);
    if (headlessSync.phase !== 'running') {
      headlessSync.sawServerRunning = false;
    }
    headlessSync.phase = 'running';
    headlessSync.markedRunningAt = Date.now();
    if (fingerprint) headlessSync.lockedFingerprint = fingerprint;
    if (turnCount > 0) headlessSync.lockedTurnCount = turnCount;
    if (typeof updatePill === 'function') updatePill();
  }
  function markHeadlessReadyRefresh(route, fingerprint = '', turnCount = 0) {
    if (!route) return;
    if (headlessSync.route !== route) resetHeadlessSyncState(route);
    headlessSync.phase = 'ready_refresh';
    if (fingerprint) headlessSync.lockedFingerprint = fingerprint;
    if (turnCount > 0) headlessSync.lockedTurnCount = turnCount;
    if (typeof updatePill === 'function') updatePill();
  }
  function syncHeadlessProgressFromSession(route, sess) {
    if (!route || !sess || typeof sess !== 'object') return;
    if (headlessSync.route !== route) resetHeadlessSyncState(route);
    const serverPhase = sess.headless_phase === 'running' ? 'running' : 'idle';
    const serverCount = Number.isFinite(Number(sess.headless_resume_count)) ? Number(sess.headless_resume_count) : 0;
    const serverLastAt = Number.isFinite(Number(sess.headless_last_resumed_at)) ? Number(sess.headless_last_resumed_at) : 0;
    if (headlessSync.baselineCount === null) {
      headlessSync.baselineCount = serverCount;
      headlessSync.baselineResumedAt = serverLastAt;
    }
    const headlessAdvanced =
      serverCount > headlessSync.baselineCount
      || (serverLastAt > 0 && serverLastAt > (headlessSync.baselineResumedAt || 0));
    if (serverPhase === 'running') {
      headlessSync.sawServerRunning = true;
      headlessSync.phase = 'running';
    } else if (headlessAdvanced) {
      headlessSync.phase = 'ready_refresh';
    } else if (headlessSync.sawServerRunning) {
      headlessSync.sawServerRunning = false;
      headlessSync.phase = 'idle';
      headlessSync.markedRunningAt = 0;
    } else if (
      headlessSync.phase === 'running'
      && headlessSync.markedRunningAt > 0
      && Date.now() - headlessSync.markedRunningAt > 12000
    ) {
      headlessSync.phase = 'idle';
      headlessSync.markedRunningAt = 0;
    }
    if (typeof updatePill === 'function') updatePill();
  }
  function canLocallyAutoResume(route = currentResumeRoute()) {
    if (!route || route !== currentResumeRoute() || bridgeOwnership.route !== route) return false;
    if (bridgeOwnership.mode === 'local') return true;
    return bridgeOwnership.mode === 'managed' && !bridgeOwnership.delegateKnown && hasActiveForegroundLease(route);
  }
  function isDelegateOwnedRoute(route = currentResumeRoute()) {
    return Boolean(route && bridgeOwnership.route === route && bridgeOwnership.delegateKnown);
  }
  function canManualPageAutomation() {
    if (location.origin !== 'https://gemini.google.com') return false;
    const route = currentResumeRoute();
    if (!route) return true;
    return !isDelegateOwnedRoute(route);
  }
  function getBridgeReportedLockModel(allowInheritToken = false) {
    if (!modelLockEnabled) return '';
    if (typeof modelLockUserCustomized !== 'undefined' && !modelLockUserCustomized) {
      return allowInheritToken ? 'inherit' : null;
    }
    return typeof getEffectiveModelLockTarget === 'function' ? getEffectiveModelLockTarget() : modelLockTarget;
  }

  function applyServerDefaultLockModel(rawDefault) {
    if (typeof rawDefault !== 'string') return;
    const serverDefault = rawDefault.trim().slice(0, 32);
    const isCustomized = typeof modelLockUserCustomized !== 'undefined' ? modelLockUserCustomized : false;
    if (!serverDefault) {
      if (typeof storedServerDefaultModel !== 'undefined') {
        storedServerDefaultModel = '';
      }
      try {
        if (typeof localStorage !== 'undefined' && CONFIG.serverDefaultModelLockStorageKey) {
          localStorage.removeItem(CONFIG.serverDefaultModelLockStorageKey);
        }
      } catch (_) {}
      if (!isCustomized) {
        const fallbackTarget = (typeof storedModelLockTarget !== 'undefined' && storedModelLockTarget)
          ? storedModelLockTarget
          : CONFIG.defaultModelLockTarget;
        if (fallbackTarget && fallbackTarget !== modelLockTarget) {
          modelLockTarget = fallbackTarget;
          if (typeof inferredTaskModeRoute !== 'undefined') inferredTaskModeRoute = '';
          if (typeof resetPassiveNotFoundBackoff === 'function') resetPassiveNotFoundBackoff();
          if (typeof updateModelLockBtn === 'function') updateModelLockBtn();
        }
      }
      return;
    }
    if (typeof storedServerDefaultModel !== 'undefined') {
      storedServerDefaultModel = serverDefault;
    }
    try {
      if (typeof localStorage !== 'undefined' && CONFIG.serverDefaultModelLockStorageKey) {
        localStorage.setItem(CONFIG.serverDefaultModelLockStorageKey, serverDefault);
      }
    } catch (_) {}
    if (!isCustomized && serverDefault !== modelLockTarget) {
      modelLockTarget = serverDefault;
      if (typeof inferredTaskModeRoute !== 'undefined') inferredTaskModeRoute = '';
      if (typeof resetPassiveNotFoundBackoff === 'function') resetPassiveNotFoundBackoff();
      if (typeof updateModelLockBtn === 'function') updateModelLockBtn();
      if (modelLockEnabled && canManualPageAutomation() && typeof ensureLockedModel === 'function') {
        ensureLockedModel({ force: true });
      }
    }
  }

  let lastPassiveDefaultsAt = 0;
  let lastPassiveRegisterSig = '';
  let lastPassiveRegisterAt = 0;

  async function fetchBridgeDefaults(opts = {}) {
    if (opts && opts.passive && Date.now() - lastPassiveDefaultsAt < 15000) {
      return null;
    }
    const reply = await localBridgePost('/activity/watcher/defaults', {}, 3000);
    if (reply?.ok) {
      lastPassiveDefaultsAt = Date.now();
    }
    if (reply?.ok && typeof reply.handoff_recommended === 'boolean') {
      handoffRecommended = reply.handoff_recommended;
      handoffSessionKb = Number.isFinite(Number(reply.session_kb)) ? Number(reply.session_kb) : 0;
      if (typeof updateHandoffBtn === 'function') updateHandoffBtn();
    }
    if (reply?.ok && typeof reply.default_lock_model === 'string') {
      applyServerDefaultLockModel(reply.default_lock_model);
    }
    return reply;
  }

  async function acquireForegroundLease(route = currentResumeRoute()) {
    if (!route || route !== currentResumeRoute()) return { ok: false, reason: 'route_changed' };
    const leasePayload = {
      action: 'acquire',
      url: location.href,
      title: (typeof document !== 'undefined' && document.title) || '',
      account_email: detectCurrentGoogleEmail(),
      lease_seconds: 75,
    };
    const reportedModel = getBridgeReportedLockModel();
    if (reportedModel !== null) leasePayload.lock_model = reportedModel;
    const reply = await localBridgePost('/activity/watcher/lease', leasePayload, 5000);
    if (currentResumeRoute() !== route) {
      if (reply?.ok && reply.lease_id) {
        localBridgePost('/activity/watcher/lease', { action: 'release', url: route, lease_id: reply.lease_id, sent: false }, 3000);
      }
      return { ok: false, reason: 'route_changed' };
    }
    if (reply?.session) {
      syncHeadlessProgressFromSession(route, reply.session);
    }
    if (reply?.ok && reply.lease_id) {
      const ttlMs = Math.max(15000, Math.min(120000, Number(reply.expires_in || 75) * 1000));
      foregroundLease = { route, id: String(reply.lease_id), expiresAt: Date.now() + ttlMs };
      return { ok: true, leaseId: String(reply.lease_id) };
    }
    clearForegroundLease(route);
    return { ok: false, reason: String(reply?.reason || 'denied') };
  }
  async function releaseForegroundLease(route, leaseId, sent = false) {
    clearForegroundLease(route);
    if (!route) return;
    await localBridgePost('/activity/watcher/lease', {
      action: 'release',
      url: route,
      lease_id: leaseId || '',
      sent: Boolean(sent),
    }, 3000);
  }
  function isPageForegroundActive() {
    if (typeof document === 'undefined') return true;
    if (document.hidden) return false;
    if (typeof document.hasFocus === 'function') {
      return document.hasFocus();
    }
    return true;
  }
  function hasOrdinaryComposerDraft(route = currentResumeRoute()) {
    if (!route) return false;
    if (typeof isDelegateOwnedRoute === 'function' && isDelegateOwnedRoute(route)) return false;
    if (typeof findComposer !== 'function' || typeof getComposerText !== 'function') return false;
    const composer = findComposer();
    return Boolean(composer && getComposerText(composer).length > 0);
  }
  async function reportCurrentSession(opts = {}) {
    const route = currentResumeRoute();
    if (!route) {
      await fetchBridgeDefaults(opts);
      return 'unknown';
    }
    const hasDraftHold = !(opts && opts.forceRelease) && hasOrdinaryComposerDraft(route);
    const isVisiblePage = isPageForegroundActive() || hasDraftHold;
    const fgVisible = hasDraftHold
      ? true
      : (typeof opts.foregroundVisible === 'boolean' ? opts.foregroundVisible : isVisiblePage);
    const registerPayload = {
      url: location.href,
      title: (typeof document !== 'undefined' && document.title) || '',
      account_email: detectCurrentGoogleEmail(),
      reset_backoff: Boolean(opts && opts.resetBackoff),
      foreground_visible: fgVisible,
      auto_resume_enabled: typeof enabled === 'boolean' ? enabled : true,
    };
    const reportedModel = getBridgeReportedLockModel(true);
    if (reportedModel !== null) registerPayload.lock_model = reportedModel;
    const passiveSig = JSON.stringify([
      route,
      registerPayload.title,
      registerPayload.account_email,
      registerPayload.foreground_visible,
      registerPayload.auto_resume_enabled,
      registerPayload.lock_model ?? '',
    ]);
    if (
      opts &&
      opts.passive &&
      !registerPayload.reset_backoff &&
      bridgeOwnership.route === route &&
      bridgeOwnership.mode !== 'unknown' &&
      !bridgeOwnership.pending &&
      bridgeOwnership.headlessPhase !== 'running' &&
      passiveSig === lastPassiveRegisterSig &&
      Date.now() - lastPassiveRegisterAt < 15000
    ) {
      return bridgeOwnership.mode;
    }
    const epoch = ++ownershipEpoch;
    const reply = await localBridgePost('/activity/watcher/register', registerPayload, 3500);
    if (reply?.ok) {
      lastPassiveRegisterSig = passiveSig;
      lastPassiveRegisterAt = Date.now();
    }
    if (currentResumeRoute() !== route || epoch !== ownershipEpoch) return 'changed';
    const previous = bridgeOwnership.route === route
      ? bridgeOwnership
      : { mode: 'unknown', delegateKnown: false, pending: false, headlessPhase: 'idle', headlessResumeCount: 0, headlessLastResumedAt: 0 };
    if (reply?.ok && typeof reply.session?.delegate_managed === 'boolean' && typeof reply.watcher_enabled === 'boolean') {
      const isRetired = Boolean(reply.session.delegate_retired) || (previous.delegateKnown && !reply.session.delegate_managed);
      const delegateKnown = Boolean(reply.session.delegate_managed) || isRetired;
      const pending = Boolean(reply.session.resume_pending);
      const headlessPhase = reply.session.headless_phase === 'running' ? 'running' : 'idle';
      const headlessResumeCount = Number.isFinite(Number(reply.session.headless_resume_count))
        ? Number(reply.session.headless_resume_count) : 0;
      const headlessLastResumedAt = Number.isFinite(Number(reply.session.headless_last_resumed_at))
        ? Number(reply.session.headless_last_resumed_at) : 0;
      // The enabled daemon owns ALL registered conversations, not just
      // delegations. Ordinary foreground tabs acquire a short lease before
      // sending locally so foreground and headless never race.
      bridgeOwnership = {
        route,
        delegateKnown,
        pending,
        headlessPhase,
        headlessResumeCount,
        headlessLastResumedAt,
        mode: isRetired ? 'retired' : reply.watcher_enabled || delegateKnown || pending ? 'managed' : 'local',
      };
      if (!delegateKnown) {
        if (opts && opts.resetBackoff) {
          resetHeadlessSyncState(route);
          headlessSync.baselineCount = headlessResumeCount;
          headlessSync.baselineResumedAt = headlessLastResumedAt;
          if (typeof updatePill === 'function') updatePill();
        } else {
          syncHeadlessProgressFromSession(route, reply.session);
        }
      }
    } else {
      bridgeOwnership = {
        route,
        delegateKnown: previous.delegateKnown,
        pending: previous.pending,
        headlessPhase: previous.headlessPhase,
        headlessResumeCount: previous.headlessResumeCount,
        headlessLastResumedAt: previous.headlessLastResumedAt,
        mode: ['managed', 'retired'].includes(previous.mode) ? previous.mode : 'unknown',
      };
    }
    if (reply?.ok && typeof reply.handoff_recommended === 'boolean') {
      handoffRecommended = reply.handoff_recommended;
      handoffSessionKb = Number.isFinite(Number(reply.session_kb)) ? Number(reply.session_kb) : 0;
      if (typeof updateHandoffBtn === 'function') updateHandoffBtn();
    }
    if (reply?.ok && typeof reply.default_lock_model === 'string') {
      applyServerDefaultLockModel(reply.default_lock_model);
    }
    if (autoApproveEnabled && canManualPageAutomation()) {
      scheduleApproveCheck();
    }
    return bridgeOwnership.mode;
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

  const BLOCKER_PROMPT_RE = /(?:请先登录|请提供|请告诉我|需要你手动|需要你动手|请手动|请确认后再|请先在设置面板|暂不[^。！？!?]{0,12}自动续接|不要自动续接)/;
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
    /(?:^|[^a-z0-9])(?:fast|thinking|pro|flash|ultra|gemini|2\.5|3\.0|3\.1|4\.0)(?:$|[^a-z0-9])|(?:快速|思考|推理|模型)/i;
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

  const TASK_MODE_LABEL_RE = /^(?:任务|任務|tasks?|task\s*mode|任务模式|任務模式)$/i;
  const CHAT_MODE_LABEL_RE = /^(?:对话|對話|聊天|chat|chat\s*mode|对话模式|對話模式)$/i;
  const MODEL_QUOTA_HINT_RE =
    /(?:用量限额|限额重置|额度已满|已达上限|usage\s*limit|limit\s*resets|quota\s*(?:exceeded|reached)|resets\s*(?:at|in))/i;

  function isModeButtonSelected(btn) {
    if (!btn) return false;
    return (
      btn.getAttribute('aria-pressed') === 'true' ||
      btn.getAttribute('aria-selected') === 'true' ||
      btn.getAttribute('aria-checked') === 'true'
    );
  }

  function detectGeminiPageMode() {
    const controlBar = document.getElementById('web-ai-local-mcp-control-bar');
    const scopeRoots = Array.from(
      document.querySelectorAll('input-area-v2, input-container, chat-window, main')
    );
    const roots = scopeRoots.length > 0 ? scopeRoots : [document.body || document.documentElement];
    const selector =
      'button.gem-segmented-button-action, button[aria-pressed], button[aria-selected], ' +
      '[role="tab"], [role="radio"]';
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
        if (controlBar && controlBar.contains(el)) continue;
        if (!isVisible(el)) continue;
        if (
          el.closest &&
          el.closest(
            'conversations-list, mat-sidenav, nav, aside, model-response, user-query, mat-dialog-container, [role="dialog"]'
          )
        ) {
          continue;
        }
        const txt = getCleanButtonText(el);
        const aria = String(el.getAttribute('aria-label') || '').trim();
        const isTaskBtn = TASK_MODE_LABEL_RE.test(txt) || TASK_MODE_LABEL_RE.test(aria);
        const isChatBtn = CHAT_MODE_LABEL_RE.test(txt) || CHAT_MODE_LABEL_RE.test(aria);
        if (!isTaskBtn && !isChatBtn) continue;

        const parent = el.parentElement;
        const group =
          (parent &&
            parent.closest &&
            parent.closest(
              'chat-spark-toggle, gem-segmented-button-row, [role="group"], [role="tablist"], [role="radiogroup"], fieldset, input-area-v2, input-container'
            )) ||
          parent;
        const siblings = group ? Array.from(group.querySelectorAll(selector)) : [];
        const hasCounterpart = siblings.some((sib) => {
          if (!sib || sib === el || !isVisible(sib)) return false;
          const st = getCleanButtonText(sib);
          const sa = String(sib.getAttribute('aria-label') || '').trim();
          return isTaskBtn
            ? CHAT_MODE_LABEL_RE.test(st) || CHAT_MODE_LABEL_RE.test(sa)
            : TASK_MODE_LABEL_RE.test(st) || TASK_MODE_LABEL_RE.test(sa);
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
      if (inferredTaskModeRoute === location.pathname) inferredTaskModeRoute = '';
      return false;
    }
    return Boolean(inferredTaskModeRoute && inferredTaskModeRoute === location.pathname);
  }

  function getEffectiveModelLockTarget() {
    if (!modelLockEnabled || !modelLockTarget) return '';
    const parsed = parseModelTarget(modelLockTarget);
    if (parsed.thinkingLevel && isTaskModeActive()) {
      return parsed.baseModel;
    }
    return modelLockTarget;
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
        const isDisabled = Boolean(item.disabled || item.getAttribute('aria-disabled') === 'true');
        if (isDisabled && MODEL_QUOTA_HINT_RE.test(txt)) {
          hasQuotaHint = true;
          continue;
        }
        const dtid = String(item.getAttribute('data-test-id') || '').toLowerCase();
        const modeId = String(item.getAttribute('data-mode-id') || '').toLowerCase();
        if (dtid.includes('upsell') || modeId.includes('upsell') || MODEL_UPGRADE_RE.test(txt)) continue;
        if (!isDisabled) visibleModelCount += 1;
      }
    }
    const baseItem = findModelMenuOption(baseModel);
    const baseSelected = Boolean(
      baseItem &&
        (baseItem.getAttribute('aria-checked') === 'true' ||
          baseItem.getAttribute('aria-selected') === 'true' ||
          baseItem.classList.contains('selected'))
    );
    return {
      visibleModelCount,
      hasThinkingSubmenu,
      hasQuotaHint,
      baseSelected,
    };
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
        if (MODEL_PICKER_KNOWN_RE.test(combined) || (modelLockTarget && matchesModelName(combined, parseModelTarget(modelLockTarget).baseModel))) return btn;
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
      /(?:^|[^a-z0-9])(?:fast|thinking|pro|flash|ultra|2\.5|3\.0|3\.1|4\.0)(?:$|[^a-z0-9])|(?:快速|思考|推理)/i;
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
    const effectiveTarget = getEffectiveModelLockTarget();
    if (!effectiveTarget) return true;
    const label = getCurrentModelPickerLabel();
    return Boolean(label && matchesModelName(label, effectiveTarget));
  }

  function showModelLockBlockedWarning(status = '') {
    const effectiveTarget = getEffectiveModelLockTarget() || modelLockTarget;
    const picker = findModelPickerButton();
    const curText = picker ? getCleanButtonText(picker) : '';
    updateModelLockBtn(`锁模型：已拦截（非${effectiveTarget}）`, true);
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
    toast.textContent = `已拦截发送：当前模型为${curDesc}，无法切回锁定的「${effectiveTarget}」${reasonTag}。如需放行请关闭「锁模型」或 Shift+点击修改目标模型。`;
    if (modelLockToastTimer !== null) clearTimeout(modelLockToastTimer);
    modelLockToastTimer = setTimeout(() => {
      modelLockToastTimer = null;
      const el = document.getElementById(toastId);
      if (el) el.remove();
    }, 6500);
  }

  function hasPageLoadingIndicator() {
    const controlBar = document.getElementById('web-ai-local-mcp-control-bar');
    const sels = 'mat-progress-bar, mat-spinner, mat-progress-spinner, [role="progressbar"]';
    for (const el of document.querySelectorAll(sels)) {
      if (!el || (controlBar && controlBar.contains(el))) continue;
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
    if (Date.now() - pageLoadCompleteAt < CONFIG.pageLoadSettleMs) {
      return { ok: false, reason: 'page_settling' };
    }
    if (hasPageLoadingIndicator()) return { ok: false, reason: 'page_loading' };
    if (!findComposer()) return { ok: false, reason: 'no_composer' };
    if (modelLockEnabled && modelLockTarget && !getCurrentModelPickerLabel()) {
      return { ok: false, reason: 'picker_loading' };
    }
    return { ok: true, reason: 'ready' };
  }

  function isModelHydratingGrace(status) {
    if (status === 'no_picker') return true;
    return status === 'option_not_found' && (!pageLoadCompleteAt || Date.now() - pageLoadCompleteAt < 20000);
  }

  async function ensureLockedModel(opts = {}) {
    const force = Boolean(opts && opts.force);
    const skipPageReady = Boolean(opts && opts.skipPageReady);
    if (!modelLockEnabled || !modelLockTarget) return { ok: true, status: 'disabled' };
    while (inFlightModelLockPromise) {
      if (!force) return { ok: false, status: 'busy' };
      try {
        await inFlightModelLockPromise;
      } catch (_) {}
      if (!modelLockEnabled || !modelLockTarget) return { ok: true, status: 'disabled' };
    }

    const pageModeBefore = detectGeminiPageMode();
    if (pageModeBefore === 'chat' && inferredTaskModeRoute === location.pathname) {
      inferredTaskModeRoute = '';
    }
    const effectiveTarget = getEffectiveModelLockTarget();
    if (!effectiveTarget) return { ok: true, status: 'disabled' };

    const prePicker = findModelPickerButton();
    if (prePicker) {
      const preLabel = `${getCleanButtonText(prePicker)} ${prePicker.getAttribute('aria-label') || ''}`.trim();
      if (matchesModelName(preLabel, effectiveTarget)) {
        resetPassiveNotFoundBackoff();
        return {
          ok: true,
          status: effectiveTarget !== modelLockTarget ? 'task_mode_base_locked' : 'already_locked',
        };
      }
    }
    if (document.readyState !== 'complete') {
      return { ok: false, status: 'page_loading' };
    }
    if (!skipPageReady && !document.hidden) {
      const ready = isPageReadyForAutoResume();
      if (!ready.ok && (ready.reason === 'page_loading' || ready.reason === 'page_settling' || ready.reason === 'picker_loading')) {
        return { ok: false, status: 'page_loading' };
      }
    }

    const now = Date.now();
    const notFoundKey = `${location.pathname}::${pageModeBefore}::${effectiveTarget.toLowerCase()}`;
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
    if (matchesModelName(currentLabel, effectiveTarget)) {
      resetPassiveNotFoundBackoff();
      return {
        ok: true,
        status: effectiveTarget !== modelLockTarget ? 'task_mode_base_locked' : 'already_locked',
      };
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
        const parsedTarget = parseModelTarget(effectiveTarget);
        const startRoute = location.pathname;
        picker.click();
        let picked = await waitForMenuOption(effectiveTarget, parsedTarget.thinkingLevel ? 600 : 1500);
        let baseSwitched = false;
        let sawThinkingSubmenu = false;
        if (!picked && parsedTarget.thinkingLevel) {
          const basePicked = await waitForMenuOption(parsedTarget.baseModel, 1000);
          if (basePicked) {
            const baseAlready = basePicked.getAttribute('aria-checked') === 'true' || basePicked.classList.contains('selected');
            if (!baseAlready) {
              clickApproveElement(basePicked);
              baseSwitched = true;
              await sleep(320);
              const stillOpen = Array.from(document.querySelectorAll('gem-menu, [role="menu"]')).some((el) => isVisible(el));
              if (!stillOpen) {
                const reopenPicker = findModelPickerButton() || picker;
                reopenPicker.click();
                await sleep(200);
              }
            }
            let subTrigger = null;
            const subDeadline = Date.now() + 1800;
            while (Date.now() < subDeadline) {
              subTrigger = findThinkingSubmenuTrigger();
              if (subTrigger) break;
              await sleep(90);
            }
            if (subTrigger) {
              sawThinkingSubmenu = true;
              try {
                subTrigger.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true }));
              } catch (_) {}
              clickApproveElement(subTrigger);
              await sleep(180);
              picked = await waitForMenuOption(parsedTarget.levelAliases, 1800);
            } else if (detectGeminiPageMode() !== 'chat') {
              // 已有任务模式会话可能隐藏了「对话/任务」切换条：若模型菜单已完整渲染且基础模型已选中、无思考等级入口且无额度耗尽提示，则判定为任务模式并降级锁定基础模型
              const menuInfo = inspectOpenModelMenuForTaskFallback(parsedTarget.baseModel);
              if (
                menuInfo.visibleModelCount >= 2 &&
                menuInfo.baseSelected &&
                !menuInfo.hasThinkingSubmenu &&
                !menuInfo.hasQuotaHint
              ) {
                await closeOpenOverlaysEscape(picker);
                await sleep(120);
                const verifyPicker = findModelPickerButton() || picker;
                const verifyLabel = `${getCleanButtonText(verifyPicker)} ${verifyPicker.getAttribute('aria-label') || ''}`.trim();
                if (location.pathname === startRoute && matchesModelName(verifyLabel, parsedTarget.baseModel)) {
                  inferredTaskModeRoute = startRoute;
                  resetPassiveNotFoundBackoff();
                  if (baseSwitched) modelLockSwitchCount += 1;
                  updateModelLockBtn();
                  reportCurrentSession();
                  return { ok: true, status: 'task_mode_base_locked' };
                }
              }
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
          return { ok: false, status: sawThinkingSubmenu ? 'level_not_found' : 'option_not_found' };
        }
        if (picked.getAttribute('aria-checked') === 'true' || picked.classList.contains('selected')) {
          await closeOpenOverlaysEscape(picker);
          resetPassiveNotFoundBackoff();
          return {
            ok: true,
            status: effectiveTarget !== modelLockTarget ? 'task_mode_base_locked' : 'already_locked',
          };
        }
        clickApproveElement(picked);
        await sleep(280);
        const afterPicker = findModelPickerButton() || picker;
        const afterLabel = `${getCleanButtonText(afterPicker)} ${afterPicker.getAttribute('aria-label') || ''}`.trim();
        const switched = matchesModelName(afterLabel, effectiveTarget);
        if (switched) {
          await closeOpenOverlaysEscape(afterPicker);
          resetPassiveNotFoundBackoff();
          modelLockSwitchCount += 1;
          updateModelLockBtn(`锁模型：已切回${effectiveTarget}`);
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
    const route = currentResumeRoute();
    if (!canLocallyAutoResume(route)) return { ok: false, reason: 'bridge_owned' };
    const composer = findComposer();
    if (!composer) return { ok: false, reason: 'no_composer' };
    if (getComposerText(composer).length > 0) {
      return { ok: false, reason: 'draft_present' };
    }

    const lockRes = await ensureLockedModel({ force: true });
    if (modelLockEnabled && lockRes && !lockRes.ok) {
      if (lockRes.status === 'page_loading') {
        return { ok: false, reason: 'page_loading', status: 'page_loading' };
      }
      return { ok: false, reason: 'model_lock_blocked', status: lockRes.status };
    }
    if (!canLocallyAutoResume(route) || !composer.isConnected) return { ok: false, reason: 'conversation_changed' };
    if (getComposerText(composer).length > 0) return { ok: false, reason: 'draft_present' };
    clearComposer(composer);
    await sleep(120);
    if (!canLocallyAutoResume(route) || !composer.isConnected) return { ok: false, reason: 'conversation_changed' };

    // 先输入 @Web AI Local MCP 触发官方连接器联想菜单
    insertTextIntoComposer(composer, `@${CONFIG.appMentionName}`);

    let pickedMention = false;
    const mentionWaitMs = document.hidden ? 4500 : 1800;
    const deadline = Date.now() + mentionWaitMs;
    while (Date.now() < deadline) {
      if (!canLocallyAutoResume(route) || !composer.isConnected) return { ok: false, reason: 'conversation_changed' };
      const option = findMentionOption(CONFIG.appMentionName);
      if (option) {
        option.click();
        pickedMention = true;
        break;
      }
      await sleep(120);
    }

    await sleep(pickedMention ? 240 : 160);
    if (!canLocallyAutoResume(route) || !composer.isConnected) return { ok: false, reason: 'conversation_changed' };
    insertTextIntoComposer(composer, ` ${CONFIG.resumeSuffix}`);
    await sleep(260);
    if (modelLockEnabled && !isCurrentModelLocked()) {
      clearComposer(composer);
      return { ok: false, reason: 'model_lock_blocked', status: 'drifted_before_send' };
    }

    const sendDeadline = Date.now() + (document.hidden ? 2500 : 1200);
    while (Date.now() < sendDeadline) {
      if (!canLocallyAutoResume(route) || !composer.isConnected) return { ok: false, reason: 'conversation_changed' };
      const sendBtn = findSendButton();
      if (sendBtn) {
        sendBtn.click();
        return { ok: true, reason: 'sent' };
      }
      await sleep(120);
    }

    clearComposer(composer);
    return { ok: false, reason: 'send_button_missing' };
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
        const lockRes = await ensureLockedModel({ force: true, skipPageReady: true });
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
        if (!ev.isTrusted || !canManualPageAutomation()) return;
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
        if (!ev.isTrusted || !canManualPageAutomation()) return;
        const modeBtn =
          ev.target && ev.target.closest
            ? ev.target.closest('button.gem-segmented-button-action, [role="tab"], [role="radio"]')
            : null;
        if (modeBtn) {
          const mt = getCleanButtonText(modeBtn);
          const ma = String(modeBtn.getAttribute('aria-label') || '').trim();
          if (
            TASK_MODE_LABEL_RE.test(mt) ||
            TASK_MODE_LABEL_RE.test(ma) ||
            CHAT_MODE_LABEL_RE.test(mt) ||
            CHAT_MODE_LABEL_RE.test(ma)
          ) {
            setTimeout(() => {
              const curMode = detectGeminiPageMode();
              lastObservedPageMode = curMode;
              if (curMode === 'chat' && inferredTaskModeRoute === location.pathname) {
                inferredTaskModeRoute = '';
              }
              resetPassiveNotFoundBackoff();
              updateModelLockBtn();
              reportCurrentSession();
            }, 180);
          }
        }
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
    /(?:cookie|通知权限|桌面通知|(?:browser\s+)?notifications?|剪贴板|clipboard|摄像头|camera|麦克风|microphone|位置信息|获取位置|geolocation|蓝牙|bluetooth|\busb\b|\bmidi\b|弹窗|pop-?ups?|本地网络|local\s+network|屏幕共享|screen\s+(?:share|capture|recording))/i;
  const APPROVE_STRONG_MCP_RE =
    /(?:web\s*ai\s*local\s*mcp|web-ai-local-mcp|local\s*mcp|\bmcp\b|工具调用|调用工具|扩展程序|关联应用|connected\s+app|search_files|list_files|batch_read|get_pending_task|report_task_done|work_gate|background_job|project_memory|handoff|check_diagnostics|build_context_pack|run_readonly_script|codegraph_explore|save_project_memory|run_command|edit_file|write_file|read_file|tool\s+call)/i;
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

  function isPermissionButtonVisible(el) {
    if (typeof getComputedStyle !== 'function') return isVisible(el);
    if (!el || el.nodeType !== 1 || !el.isConnected) return false;
    for (let cur = el, depth = 0; cur && cur.nodeType === 1 && depth < 24; cur = cur.parentElement, depth++) {
      if (cur.hasAttribute && (cur.hasAttribute('hidden') || cur.getAttribute('aria-hidden') === 'true')) {
        return false;
      }
      const cst = getComputedStyle(cur);
      if (cst.display === 'none' || cst.visibility === 'hidden') return false;
    }
    const style = getComputedStyle(el);
    const inDialog = Boolean(
      el.closest &&
        el.closest('mat-dialog-container, dialog, [role="dialog"], [role="alertdialog"], .cdk-overlay-pane')
    );
    const opacity = parseFloat(style.opacity || '1');
    if (opacity <= 0 && !document.hidden && !inDialog) return false;
    if (document.hidden && inDialog) return true;
    if (typeof el.getBoundingClientRect === 'function') {
      const rect = el.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0;
    }
    return true;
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
        isPermissionButtonVisible(root) &&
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
    if (!autoApproveEnabled || !canManualPageAutomation()) return false;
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
      const curRoute = currentResumeRoute();
      if (enabled && !ev.shiftKey && curRoute && headlessSync.route === curRoute && headlessSync.phase === 'ready_refresh') {
        location.reload();
        return;
      }
      if (ev.shiftKey) {
        consecutiveCount = 0;
        if (curRoute && headlessSync.route === curRoute && headlessSync.phase !== 'running') {
          resetHeadlessSyncState(curRoute);
        }
        updatePill();
        pill.blur();
        return;
      }
      enabled = !enabled;
      localStorage.setItem(CONFIG.storageKey, String(enabled));
      let leaseIdToRelease = '';
      if (enabled) {
        consecutiveCount = 0;
      } else {
        pendingStableFingerprint = '';
        pendingStableTicks = 0;
        if (curRoute && !isTriggering && hasActiveForegroundLease(curRoute)) {
          leaseIdToRelease = foregroundLease.id;
          clearForegroundLease(curRoute);
        }
      }
      updatePill();
      const reportPromise = reportCurrentSession();
      if (leaseIdToRelease) {
        reportPromise.finally(() => releaseForegroundLease(curRoute, leaseIdToRelease, false));
      }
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
    modelLockBtn.title = '开启后，发送前及空闲时自动锁定目标模型（默认 Pro 高）；Shift+点击可修改目标模型名';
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
          storedModelLockTarget = modelLockTarget;
          modelLockUserCustomized = true;
          localStorage.setItem(CONFIG.modelLockUserCustomizedStorageKey, '1');
          localStorage.setItem(CONFIG.modelLockTargetStorageKey, modelLockTarget);
          modelLockEnabled = true;
          localStorage.setItem(CONFIG.modelLockStorageKey, 'true');
          inferredTaskModeRoute = '';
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
      inferredTaskModeRoute = '';
      resetPassiveNotFoundBackoff();
      updateModelLockBtn();
      reportCurrentSession();
      if (modelLockEnabled) ensureLockedModel({ force: true });
      modelLockBtn.blur();
    });

    const handoffBtn = document.createElement('button');
    handoffBtn.id = 'web-ai-local-mcp-handoff-btn';
    handoffBtn.type = 'button';
    handoffBtn.tabIndex = -1;
    handoffBtn.style.cssText = baseBtnCss;
    handoffBtn.title = '一键保存当前任务接力快照并打开干净新对话（自动预填唤醒词）；Shift+点击在当前页切换';
    handoffBtn.addEventListener('mousedown', (ev) => {
      ev.preventDefault();
    });
    handoffBtn.addEventListener('click', (ev) => {
      triggerOneClickNewWindowHandoff(Boolean(ev.shiftKey));
      handoffBtn.blur();
    });

    bar.appendChild(handoffBtn);
    bar.appendChild(modelLockBtn);
    bar.appendChild(approveBtn);
    bar.appendChild(mentionBtn);
    bar.appendChild(pill);
    document.body.appendChild(bar);
    updateHandoffBtn();
    updateModelLockBtn();
    updateAutoApproveBtn();
    updateAutoMentionBtn();
    updatePill();
  }

  function updateHandoffBtn(extra = '') {
    const btn = document.getElementById('web-ai-local-mcp-handoff-btn');
    if (!btn) return;
    if (extra) {
      btn.textContent = extra;
      btn.style.opacity = '0.98';
      btn.style.borderColor = 'rgba(52,211,153,0.92)';
      return;
    }
    if (handoffRecommended) {
      btn.textContent = '换新窗·防压缩';
      btn.style.opacity = '0.98';
      btn.style.borderColor = 'rgba(251,191,36,0.95)';
      btn.title = `本会话工具输出累计约 ${handoffSessionKb} KB，建议点此一键保存接力快照并打开干净新对话防压缩断连；Shift+点击在当前页切换`;
    } else {
      btn.textContent = '换新窗';
      btn.style.opacity = '0.76';
      btn.style.borderColor = 'rgba(148,163,184,0.38)';
      btn.title = '一键保存当前任务接力快照并打开干净新对话（自动预填唤醒词）；Shift+点击在当前页切换';
    }
  }

  async function triggerOneClickNewWindowHandoff(inPlace = false) {
    updateHandoffBtn('换新窗：保存中...');
    try {
      const prepReply = await localBridgePost(
        '/activity/watcher/handoff_prepare',
        { title: (typeof document !== 'undefined' && document.title) || '' },
        5000
      );
      if (prepReply?.ok && typeof prepReply.default_lock_model === 'string') {
        applyServerDefaultLockModel(prepReply.default_lock_model);
      }
    } catch (_) {}
    try {
      localStorage.setItem(
        CONFIG.pendingHandoffStorageKey,
        JSON.stringify({
          ts: Date.now(),
          prompt: CONFIG.handoffPromptText,
          fromTab: TAB_INSTANCE_ID,
          inPlace: Boolean(inPlace),
        })
      );
    } catch (_) {}
    handoffRecommended = false;
    handoffSessionKb = 0;
    updateHandoffBtn('换新窗：已就绪');
    if (handoffFeedbackTimer !== null) clearTimeout(handoffFeedbackTimer);
    handoffFeedbackTimer = setTimeout(() => {
      handoffFeedbackTimer = null;
      updateHandoffBtn();
    }, 3000);
    const uMatch = location.pathname.match(/^\/u\/(\d+)\//);
    const newChatUrl = uMatch ? `${location.origin}/u/${uMatch[1]}/app` : `${location.origin}/app`;
    if (inPlace) {
      location.href = newChatUrl;
    } else {
      window.open(newChatUrl, '_blank', 'noopener');
    }
  }

  async function tryConsumePendingHandoffPrefill() {
    if (handoffPrefillRunning) return;
    if (!/^\/(?:u\/\d+\/)?app\/?$/.test(location.pathname)) return;
    let raw = '';
    try {
      raw = localStorage.getItem(CONFIG.pendingHandoffStorageKey) || '';
    } catch (_) {
      return;
    }
    if (!raw) return;
    let data = null;
    try {
      data = JSON.parse(raw);
    } catch (_) {
      try {
        localStorage.removeItem(CONFIG.pendingHandoffStorageKey);
      } catch (_) {}
      return;
    }
    if (!data || !data.prompt || !Number.isFinite(Number(data.ts)) || Date.now() - Number(data.ts) > 120000) {
      try {
        localStorage.removeItem(CONFIG.pendingHandoffStorageKey);
      } catch (_) {}
      return;
    }
    if (!data.inPlace && data.fromTab && data.fromTab === TAB_INSTANCE_ID) {
      return;
    }
    handoffPrefillRunning = true;
    try {
      let composer = null;
      const deadline = Date.now() + 8000;
      while (Date.now() < deadline) {
        if (!/^\/(?:u\/\d+\/)?app\/?$/.test(location.pathname)) return;
        composer = findComposer();
        if (composer) break;
        await sleep(250);
      }
      if (!composer) return;
      try {
        localStorage.removeItem(CONFIG.pendingHandoffStorageKey);
      } catch (_) {}
      if (getComposerText(composer).length > 0) return;
      insertTextIntoComposer(composer, String(data.prompt));
      composer.focus();
      updateHandoffBtn('已预填接力词·按回车发送');
      if (handoffFeedbackTimer !== null) clearTimeout(handoffFeedbackTimer);
      handoffFeedbackTimer = setTimeout(() => {
        handoffFeedbackTimer = null;
        updateHandoffBtn();
      }, 5000);
    } finally {
      handoffPrefillRunning = false;
    }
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
      const effectiveTarget = getEffectiveModelLockTarget() || modelLockTarget;
      const taskModeTag = isTaskModeActive() && effectiveTarget !== modelLockTarget ? '·任务' : '';
      const suffix = modelLockSwitchCount > 0 ? ` (${modelLockSwitchCount})` : '';
      btn.textContent = `锁模型：${effectiveTarget}${taskModeTag}${suffix}`;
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
    const curRoute = currentResumeRoute();
    const syncActive = Boolean(curRoute && headlessSync.route === curRoute);
    if (!enabled) {
      pill.textContent = `MCP 续接：已暂停 (${consecutiveCount})`;
      pill.style.opacity = '0.62';
      pill.style.borderColor = 'rgba(255,255,255,0.16)';
      pill.title = '点击切换 MCP 自动续接开关；按住 Shift 点击清零计数';
      return;
    }
    pill.style.opacity = '0.96';
    if (extra) {
      pill.textContent = `MCP 续接：${extra}`;
      return;
    }
    if (syncActive && headlessSync.phase === 'ready_refresh') {
      pill.textContent = 'MCP 续接：无头已完成 · 点此刷新';
      pill.style.borderColor = 'rgba(52,211,153,0.95)';
      pill.title = '后台无头续接已完成，点击此处刷新页面查看最新回复';
      return;
    }
    if (syncActive && headlessSync.phase === 'running') {
      pill.textContent = 'MCP 续接：无头处理中 · 勿手发';
      pill.style.borderColor = 'rgba(251,191,36,0.92)';
      pill.title = '后台无头 Chrome 正在处理本对话，请勿手动发送以免冲突；完成后将提示刷新';
      return;
    }
    pill.style.borderColor = 'rgba(255,255,255,0.16)';
    pill.title = '点击切换 MCP 自动续接开关；按住 Shift 点击清零计数';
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
      pageLoadCompleteAt = document.readyState === 'complete' ? Date.now() : 0;
      consecutiveCount = 0;
      pendingStableFingerprint = '';
      pendingStableTicks = 0;
      blockedModelLockKey = '';
      inferredTaskModeRoute = '';
      lastObservedPageMode = 'unknown';
      clearForegroundLease();
      resetHeadlessSyncState(currentResumeRoute());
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
      updateModelLockBtn();
      updateHandoffBtn();
      updatePill();
      reportCurrentSession();
      tryConsumePendingHandoffPrefill();
      return;
    }
    const observedMode = detectGeminiPageMode();
    if (observedMode !== lastObservedPageMode) {
      lastObservedPageMode = observedMode;
      if (observedMode === 'chat' && inferredTaskModeRoute === location.pathname) {
        inferredTaskModeRoute = '';
      }
      resetPassiveNotFoundBackoff();
      updateModelLockBtn();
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

    if (
      canManualPageAutomation() &&
      modelLockEnabled &&
      isPageForegroundActive() &&
      !isMentionMenuOpen() &&
      !inFlightModelLockPromise &&
      isPageReadyForAutoResume().ok
    ) {
      ensureLockedModel({ force: false });
    }

    const curRoute = currentResumeRoute();
    const latest = getLatestModelResponse();
    if (curRoute && headlessSync.route === curRoute && headlessSync.phase !== 'idle') {
      if (latest && headlessSync.lockedTurnCount > 0 && latest.count > headlessSync.lockedTurnCount) {
        resetHeadlessSyncState(curRoute);
        updatePill();
      } else {
        if (headlessSync.phase === 'running' && Date.now() - lastHeadlessSyncPollAt >= 6000) {
          lastHeadlessSyncPollAt = Date.now();
          reportCurrentSession();
        }
        updatePill();
        return;
      }
    }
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
    const effectiveTargetForKey = getEffectiveModelLockTarget() || modelLockTarget;
    const lockBlockKey = `${fingerprint}::${effectiveTargetForKey.toLowerCase()}`;
    if (modelLockEnabled && blockedModelLockKey === lockBlockKey) return;

    // 慢刷新或页面尚未完成水合时暂不触发自动续接，避免思考等级菜单未加载就提前按默认低思考发出
    if (!document.hidden) {
      const pageReady = isPageReadyForAutoResume();
      if (!pageReady.ok) {
        pendingStableFingerprint = '';
        pendingStableTicks = 0;
        updatePill('等待页面加载完成...');
        return;
      }
    }

    // 连续两次检查均未在生成中且末尾指纹一致，避免流式间隙提前触发
    if (fingerprint !== pendingStableFingerprint) {
      pendingStableFingerprint = fingerprint;
      pendingStableTicks = 1;
      return;
    }
    pendingStableTicks += 1;
    if (pendingStableTicks < 2) return;

    // 已知非委派普通对话在输入框有草稿时直接暂停，避免每次冷却到期先闪「正在续接...」并冗余请求桥接
    if (bridgeOwnership.route === curRoute && !bridgeOwnership.delegateKnown) {
      const preComposer = findComposer();
      if (preComposer && getComposerText(preComposer).length > 0) {
        updatePill('输入中已暂停续接');
        return;
      }
    }

    isTriggering = true;
    pendingStableFingerprint = '';
    pendingStableTicks = 0;
    const inBackground = !isPageForegroundActive();
    updatePill(inBackground ? '后台移交无头续接...' : '正在续接...');
    let acquiredLeaseId = '';
    let localResumeSent = false;
    const activeRoute = currentResumeRoute();
    try {
      const route = activeRoute;
      const ownership = await reportCurrentSession();
      const current = getLatestModelResponse();
      if (!route || route !== currentResumeRoute() || isGenerating() || !current?.text
          || !hasStandaloneSentinel(current.text)
          || fingerprint !== `${location.pathname}::${current.count}::${current.text.slice(-260)}`) {
        return;
      }
      if (ownership !== 'managed' && ownership !== 'local') {
        updatePill('等待确认续接归属，未发送');
        lastTriggerAt = Date.now();
        return;
      }
      if (!bridgeOwnership.delegateKnown && headlessSync.route === route && headlessSync.phase !== 'idle') {
        lastHandledFingerprint = fingerprint;
        headlessSync.lockedTurnCount = current.count;
        lastTriggerAt = Date.now();
        updatePill();
        return;
      }

      // 普通对话在前台活跃且输入框无草稿时，优先申请本机短租约在本页直发；输入框有草稿时暂停自动续接，绝不悄悄转交无头后台代发；窗口隐藏或失焦/被遮挡时直接移交无头守护。
      const bgNow = !isPageForegroundActive();
      if (hasOrdinaryComposerDraft(route)) {
        lastTriggerAt = Date.now();
        updatePill('输入中已暂停续接');
        return;
      }
      let useHeadless = ownership === 'managed' && (bridgeOwnership.delegateKnown || bgNow);
      if (ownership === 'managed' && !useHeadless) {
        const leaseRes = await acquireForegroundLease(route);
        if (leaseRes.ok) {
          acquiredLeaseId = leaseRes.leaseId;
        } else if (leaseRes.reason === 'headless_in_progress' || leaseRes.reason === 'headless_cooldown') {
          lastHandledFingerprint = fingerprint;
          lastTriggerAt = Date.now();
          if (headlessSync.route === route && headlessSync.phase === 'ready_refresh') {
            headlessSync.lockedFingerprint = fingerprint;
            headlessSync.lockedTurnCount = current.count;
            updatePill();
          } else {
            markHeadlessRunning(route, fingerprint, current.count);
          }
          return;
        } else if (leaseRes.reason === 'foreground_leased' || leaseRes.reason === 'cooldown') {
          lastTriggerAt = Date.now();
          updatePill('同会话其他窗口续接中...');
          return;
        } else if (leaseRes.reason === 'delegate_retired') {
          bridgeOwnership = { ...bridgeOwnership, route, mode: 'retired', delegateKnown: true };
          lastHandledFingerprint = fingerprint;
          lastTriggerAt = Date.now();
          updatePill('委派已结束');
          return;
        } else if (leaseRes.reason === 'delegate_managed') {
          bridgeOwnership = { ...bridgeOwnership, route, mode: 'managed', delegateKnown: true };
          useHeadless = true;
        } else {
          lastTriggerAt = Date.now();
          updatePill('守护待确认，未重复发送');
          return;
        }
      }

      // 委派会话或后台标签页交由本机无头 Chrome 守护代发 @Web AI Local MCP 继续。
      if (useHeadless || document.hidden) {
        if (acquiredLeaseId) {
          await releaseForegroundLease(route, acquiredLeaseId, false);
          acquiredLeaseId = '';
        }
        const triggerPayload = {
          url: location.href,
          title: document.title || '',
          account_email: detectCurrentGoogleEmail(),
          fingerprint,
        };
        const reportedModel = getBridgeReportedLockModel(false);
        if (!isDelegateOwnedRoute(route) && reportedModel !== null) {
          triggerPayload.lock_model = reportedModel;
        }
        const remote = await localBridgePost('/activity/watcher/trigger', triggerPayload, 50000);
        if (remote && remote.ok) {
          lastHandledFingerprint = fingerprint;
          consecutiveCount += 1;
          lastTriggerAt = Date.now();
          if (remote.reason === 'already_resumed') {
            markHeadlessReadyRefresh(route, fingerprint, current.count);
          } else {
            markHeadlessRunning(route, fingerprint, current.count);
          }
          return;
        }
        if (remote && remote.reason === 'model_lock_blocked') {
          blockedModelLockKey = lockBlockKey;
          showModelLockBlockedWarning(remote.status || 'headless_blocked');
          lastTriggerAt = Date.now();
          updatePill(`已拦截·非${getEffectiveModelLockTarget() || modelLockTarget}`);
          return;
        }
        if (remote && (remote.reason === 'in_progress' || remote.reason === 'timeout' || remote.reason === 'cooldown')) {
          // 无头端已在处理或冷却中，持久锁定胶囊避免 2.5 秒后回跳监听中并诱发手发撞车
          lastHandledFingerprint = fingerprint;
          lastTriggerAt = Date.now();
          markHeadlessRunning(route, fingerprint, current.count);
          return;
        }
        // A managed conversation never falls back to the page. For an
        // ordinary conversation, only an explicit disabled watcher proves
        // no headless submission was attempted; transport errors do not.
        if (ownership === 'managed' || remote?.reason !== 'watcher_disabled') {
          updatePill('守护待确认，未重复发送');
          lastTriggerAt = Date.now();
          return;
        }
      }
      if (!canLocallyAutoResume(route)) return;

      const outcome = await triggerAutoResume();
      if (outcome.ok) {
        localResumeSent = true;
        lastHandledFingerprint = fingerprint;
        consecutiveCount += 1;
        lastTriggerAt = Date.now();
        updatePill(`已续接 (${consecutiveCount})`);
      } else if (outcome.reason === 'page_loading') {
        if (acquiredLeaseId) {
          await releaseForegroundLease(route, acquiredLeaseId, false);
          acquiredLeaseId = '';
        }
        updatePill('等待页面加载完成...');
      } else if (outcome.reason === 'model_lock_blocked') {
        if (isModelHydratingGrace(outcome.status)) {
          if (acquiredLeaseId) {
            await releaseForegroundLease(route, acquiredLeaseId, false);
            acquiredLeaseId = '';
          }
          lastTriggerAt = Date.now() - Math.max(0, CONFIG.cooldownMs - 2500);
          updatePill('等待模型加载...');
        } else {
          showModelLockBlockedWarning(outcome.status);
          blockedModelLockKey = lockBlockKey;
          lastTriggerAt = Date.now();
          updatePill(`已拦截·非${getEffectiveModelLockTarget() || modelLockTarget}`);
        }
      } else if (outcome.reason === 'draft_present') {
        if (acquiredLeaseId) {
          await releaseForegroundLease(route, acquiredLeaseId, false);
          acquiredLeaseId = '';
        }
        // 前台输入框已有用户草稿时直接暂停自动续接，绝不静默移交无头代发，也不写入 lastHandledFingerprint 以便清空草稿后可恢复
        lastTriggerAt = Date.now();
        updatePill('输入中已暂停续接');
      } else {
        updatePill('未找到输入框');
      }
    } catch (err) {
      console.error('[web-ai-local-mcp auto-resume]', err);
      updatePill('触发失败');
    } finally {
      if (acquiredLeaseId) {
        await releaseForegroundLease(activeRoute, acquiredLeaseId, localResumeSent);
      }
      isTriggering = false;
      if (!isPageForegroundActive()) {
        reportCurrentSession({ foregroundVisible: false });
      }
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
      const blobUrl = URL.createObjectURL(blob);
      let blobRevoked = false;
      const revokeBlob = () => {
        if (!blobRevoked) {
          blobRevoked = true;
          try { URL.revokeObjectURL(blobUrl); } catch (_) {}
        }
      };
      let worker;
      try {
        worker = new Worker(blobUrl);
      } catch (err) {
        revokeBlob();
        throw err;
      }
      setTimeout(revokeBlob, 5000);
      worker.onerror = revokeBlob;
      worker.onmessage = () => {
        revokeBlob();
        if (autoApproveEnabled) tryAutoApprovePermission();
        if (enabled && !isTriggering && !isAutoMentionSending) pollLoop();
      };
    } catch (err) {
      // 若页面 CSP 禁止 Blob Worker，则自动退回主线程 setInterval + MutationObserver
      try {
        console.warn('[web-ai-local-mcp] Background Blob Worker unavailable, using main-thread timer:', err?.message || err);
      } catch (_) {}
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
    tryConsumePendingHandoffPrefill();
    setInterval(() => reportCurrentSession({ passive: true }), 45000);
    if (document.body) {
      const observer = new MutationObserver(() => {
        if (autoApproveEnabled) scheduleApproveCheck();
        if (enabled && !isTriggering && !isAutoMentionSending) scheduleMutationCheck();
      });
      observer.observe(document.body, { childList: true, subtree: true, characterData: true });
    }
    window.addEventListener('pagehide', () => {
      if (blurHandoffTimer !== null) {
        clearTimeout(blurHandoffTimer);
        blurHandoffTimer = null;
      }
      reportCurrentSession({ foregroundVisible: false, forceRelease: true });
    });
    document.addEventListener('visibilitychange', () => {
      if (blurHandoffTimer !== null) {
        clearTimeout(blurHandoffTimer);
        blurHandoffTimer = null;
      }
      const route = currentResumeRoute();
      if (document.hidden) {
        if (!hasOrdinaryComposerDraft(route) && !isTriggering && hasActiveForegroundLease(route)) {
          releaseForegroundLease(route, foregroundLease.id, false);
        }
        reportCurrentSession({ foregroundVisible: false });
      } else {
        reportCurrentSession({ foregroundVisible: isPageForegroundActive() });
      }
      if (autoApproveEnabled) scheduleApproveCheck();
      if (enabled && !isTriggering && !isAutoMentionSending) scheduleMutationCheck();
    });
    window.addEventListener('blur', () => {
      if (autoApproveEnabled) scheduleApproveCheck();
      if (blurHandoffTimer !== null) clearTimeout(blurHandoffTimer);
      blurHandoffTimer = setTimeout(() => {
        blurHandoffTimer = null;
        const route = currentResumeRoute();
        if (!isPageForegroundActive() && !hasOrdinaryComposerDraft(route)) {
          if (!isTriggering && hasActiveForegroundLease(route)) {
            releaseForegroundLease(route, foregroundLease.id, false);
          }
          reportCurrentSession({ foregroundVisible: false });
        }
      }, 2500);
    });
    window.addEventListener('focus', () => {
      if (blurHandoffTimer !== null) {
        clearTimeout(blurHandoffTimer);
        blurHandoffTimer = null;
      }
      const reportPromise = isPageForegroundActive()
        ? reportCurrentSession({ foregroundVisible: true })
        : Promise.resolve();
      if (autoApproveEnabled) scheduleApproveCheck();
      reportPromise.finally(() => {
        if (enabled && !isTriggering && !isAutoMentionSending) scheduleMutationCheck();
      });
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
        inferredTaskModeRoute = '';
        resetPassiveNotFoundBackoff();
        updateModelLockBtn();
        reportCurrentSession();
      } else if (ev.key === CONFIG.modelLockUserCustomizedStorageKey) {
        modelLockUserCustomized = ev.newValue === '1';
        const curStored = (localStorage.getItem(CONFIG.modelLockTargetStorageKey) || '').trim();
        storedModelLockTarget = curStored;
        modelLockTarget = modelLockUserCustomized
          ? (curStored || CONFIG.defaultModelLockTarget)
          : (storedServerDefaultModel || curStored || CONFIG.defaultModelLockTarget);
        inferredTaskModeRoute = '';
        resetPassiveNotFoundBackoff();
        updateModelLockBtn();
        reportCurrentSession();
      } else if (ev.key === CONFIG.serverDefaultModelLockStorageKey) {
        storedServerDefaultModel = (ev.newValue || '').trim().slice(0, 32);
        if (!modelLockUserCustomized) {
          modelLockTarget = storedServerDefaultModel || storedModelLockTarget || CONFIG.defaultModelLockTarget;
          inferredTaskModeRoute = '';
          resetPassiveNotFoundBackoff();
          updateModelLockBtn();
        }
      } else if (ev.key === CONFIG.modelLockTargetStorageKey) {
        const nextVal = (ev.newValue || '').trim();
        storedModelLockTarget = nextVal;
        modelLockUserCustomized =
          localStorage.getItem(CONFIG.modelLockUserCustomizedStorageKey) === '1'
          || (Boolean(nextVal) && nextVal !== CONFIG.defaultModelLockTarget);
        modelLockTarget = modelLockUserCustomized
          ? (nextVal || CONFIG.defaultModelLockTarget)
          : (storedServerDefaultModel || nextVal || CONFIG.defaultModelLockTarget);
        inferredTaskModeRoute = '';
        resetPassiveNotFoundBackoff();
        updateModelLockBtn();
        reportCurrentSession();
      } else if (ev.key === CONFIG.storageKey) {
        enabled = ev.newValue !== 'false';
        const curRoute = currentResumeRoute();
        let leaseIdToRelease = '';
        if (!enabled) {
          pendingStableFingerprint = '';
          pendingStableTicks = 0;
          if (curRoute && !isTriggering && hasActiveForegroundLease(curRoute)) {
            leaseIdToRelease = foregroundLease.id;
            clearForegroundLease(curRoute);
          }
        }
        updatePill();
        const reportPromise = reportCurrentSession();
        if (leaseIdToRelease) {
          reportPromise.finally(() => releaseForegroundLease(curRoute, leaseIdToRelease, false));
        }
      }
    });
  }, 1500);
})();
