/**
 * Manifest V3 Service Worker for Web AI Local MCP — Gemini Helper.
 *
 * Full v3.0 capabilities:
 * - Alarm-driven tab inspection, tiered auto-approve, and auto-resume.
 * - Full local MCP bridge (`http://127.0.0.1:8765`) coordination:
 *   - `/activity/watcher/defaults`: inherits server default lock model.
 *   - `/activity/watcher/register`: registers active Gemini sessions & receives
 *     `delegate_managed`, `headless_phase`, and `handoff_recommended` status.
 *   - `/activity/watcher/lease`: coordinates foreground lease so MV3 & headless
 *     never double-send on the same turn.
 *   - `/activity/watcher/trigger`: hands off background/frozen tabs to local
 *     Playwright headless auto-resume seamlessly.
 *   - `/activity/watcher/handoff_prepare`: one-click new-window handoff with
 *     per-tab `chrome.storage.local` prefill (zero `localStorage` race).
 */

import {
  ALARM_NAME,
  DEFAULT_SETTINGS,
  LOCAL_BRIDGE_ORIGIN,
  buildNewChatUrl,
  buildResumePrompt,
  decideTabResume,
  extractConversationId,
  isGeminiConversationUrl,
  normalizeSettings,
} from './logic.js';

const MAX_LOG_ENTRIES = 12;
const BRIDGE_TIMEOUT_MS = 3500;
const TRIGGER_TIMEOUT_MS = 50_000;
const HANDOFF_TTL_MS = 120_000;
const DEFAULT_HANDOFF_PROMPT = '读取接力快照并继续当前任务';

let inFlightScan = null;
let storageQueue = Promise.resolve();

function serializeStorage(fn) {
  const run = storageQueue.catch(() => {}).then(fn);
  storageQueue = run.catch(() => {});
  return run;
}

function resolveBridgeLockModel(settings) {
  if (!settings?.modelLockEnabled) return 'off';
  if (settings.modelLockUserCustomized && settings.modelLockTarget) {
    return settings.modelLockTarget;
  }
  return 'inherit';
}

function buildBridgeStateFromReg(reg, prevState = {}) {
  const sessInfo = (reg?.session && typeof reg.session === 'object') ? reg.session : {};
  return {
    ...prevState,
    delegateManaged: Boolean(sessInfo.delegate_managed ?? reg?.delegate_managed),
    delegateRetired: Boolean(sessInfo.delegate_retired ?? reg?.delegate_retired),
    headlessPhase: String(sessInfo.headless_phase ?? reg?.headless_phase ?? ''),
    headlessResumeCount: Number(sessInfo.headless_resume_count ?? reg?.headless_resume_count ?? 0),
    headlessLastResumedAt: Number(sessInfo.headless_last_resumed_at ?? reg?.headless_last_resumed_at ?? 0),
    watcherEnabled: reg?.watcher_enabled !== false,
    handoffRecommended: Boolean(reg?.handoff_recommended),
    handoffSessionKb: Number(reg?.session_kb ?? reg?.handoff_session_kb ?? 0),
    updatedAt: Date.now(),
  };
}

async function bridgePost(endpoint, payload = {}, timeoutMs = BRIDGE_TIMEOUT_MS) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const resp = await fetch(`${LOCAL_BRIDGE_ORIGIN}${endpoint}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal: ctrl.signal,
    });
    if (!resp.ok) {
      console.warn('[MCP MV3] Bridge POST non-OK:', endpoint, resp.status);
      return null;
    }
    return await resp.json().catch(() => null);
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

async function loadSettings() {
  const { settings } = await chrome.storage.local.get('settings');
  return normalizeSettings(settings || DEFAULT_SETTINGS);
}

async function maybeApplyServerDefaultLockModel(defaultModel) {
  const clean = String(defaultModel || '').trim();
  if (!clean) return;
  await serializeStorage(async () => {
    const settings = await loadSettings();
    if (settings.modelLockUserCustomized) return;
    if (settings.modelLockTarget === clean) return;
    await chrome.storage.local.set({
      settings: normalizeSettings({ ...settings, modelLockTarget: clean }),
    });
  });
}

async function patchSettingsAtomically(patch) {
  if (!patch || typeof patch !== 'object') return loadSettings();
  return await serializeStorage(async () => {
    const current = await loadSettings();
    const next = normalizeSettings({ ...current, ...patch });
    await chrome.storage.local.set({ settings: next });
    return next;
  });
}

async function syncBridgeDefaults() {
  const data = await bridgePost('/activity/watcher/defaults', {});
  if (data && data.default_lock_model) {
    await maybeApplyServerDefaultLockModel(data.default_lock_model);
  }
  return data;
}

async function loadSessionState() {
  const store = chrome.storage.session || chrome.storage.local;
  const { tabRecords = {}, activityLog = [], bridgeStates = {} } = await store.get([
    'tabRecords',
    'activityLog',
    'bridgeStates',
  ]);
  return { tabRecords, activityLog, bridgeStates };
}

async function saveSessionState(tabRecords, activityLog, bridgeStates = undefined) {
  const store = chrome.storage.session || chrome.storage.local;
  const payload = {
    tabRecords,
    activityLog: activityLog.slice(0, MAX_LOG_ENTRIES),
  };
  if (bridgeStates !== undefined) payload.bridgeStates = bridgeStates;
  await store.set(payload);
}

function appendLog(activityLog, entry) {
  return [
    { at: Date.now(), ...entry },
    ...activityLog,
  ].slice(0, MAX_LOG_ENTRIES);
}

async function ensureAlarm(settings) {
  const existing = await chrome.alarms.get(ALARM_NAME);
  if (!settings.enabled) {
    if (existing) await chrome.alarms.clear(ALARM_NAME);
    return;
  }
  const periodInMinutes = settings.pollIntervalMin;
  if (!existing || existing.periodInMinutes !== periodInMinutes) {
    await chrome.alarms.create(ALARM_NAME, { periodInMinutes });
  }
}

async function sendTabMessageWithInject(tabId, payload) {
  try {
    return await chrome.tabs.sendMessage(tabId, payload);
  } catch {
    try {
      await chrome.scripting.executeScript({
        target: { tabId },
        files: ['content.js'],
      });
      return await chrome.tabs.sendMessage(tabId, payload);
    } catch (err) {
      console.warn('[MCP MV3] Tab messaging/injection failed for tab', tabId, err);
      throw err;
    }
  }
}

async function triggerHeadlessFallback(tab, settings, accountEmail = '') {
  if (!settings.headlessFallback || !isGeminiConversationUrl(tab.url)) return null;
  const payload = {
    url: tab.url,
    title: tab.title || '',
    lock_model: resolveBridgeLockModel(settings),
    source: 'chrome_mv3_extension',
  };
  if (accountEmail) payload.account_email = String(accountEmail).trim().toLowerCase();
  return await bridgePost('/activity/watcher/trigger', payload, TRIGGER_TIMEOUT_MS);
}

function describeTriggerOutcome(trig) {
  if (!trig || typeof trig !== 'object') return { ok: false, reason: 'bridge_unreachable', detail: 'Headless bridge unreachable' };
  const reason = String(trig.reason || trig.status || '').trim();
  if (trig.ok) {
    return { ok: true, reason: reason || 'triggered', detail: 'Triggered local headless auto-resume' };
  }
  const knownMap = {
    already_resumed: 'Headless already resumed this turn',
    model_lock_blocked: 'Headless blocked by model lock mismatch',
    in_progress: 'Headless resume already in progress',
    timeout: 'Headless trigger timed out',
    cooldown: 'Headless trigger in cooldown',
    watcher_disabled: 'Local watcher is disabled',
  };
  return {
    ok: false,
    reason: reason || 'trigger_rejected',
    detail: knownMap[reason] || `Headless trigger skipped (${reason || 'unknown'})`,
  };
}

async function registerTabWithBridge(tab, settings, { accountEmail = '', hasDraft = false, foregroundVisible = null, resetBackoff = false } = {}) {
  if (!tab?.url || !isGeminiConversationUrl(tab.url)) return null;
  const fgVisible = foregroundVisible !== null
    ? Boolean(foregroundVisible || hasDraft)
    : Boolean((tab.active && !tab.discarded) || hasDraft);
  const payload = {
    url: tab.url,
    title: tab.title || '',
    foreground_visible: fgVisible,
    auto_resume_enabled: Boolean(settings.autoResume),
    lock_model: resolveBridgeLockModel(settings),
  };
  if (accountEmail) payload.account_email = String(accountEmail).trim().toLowerCase();
  if (resetBackoff) payload.reset_backoff = true;
  return await bridgePost('/activity/watcher/register', payload);
}

async function runScanOnce() {
  const settings = await loadSettings();
  if (!settings.enabled) {
    return { ok: true, scanned: 0, actions: 0, skipped: 'disabled' };
  }

  const tabs = await chrome.tabs.query({ url: 'https://gemini.google.com/*' });
  const liveTabIds = new Set(tabs.map((t) => String(t.id || '')));
  const { tabRecords: initialRecords, bridgeStates: initialBridgeStates } = await serializeStorage(() => loadSessionState());

  const updates = new Map();
  const bridgeUpdates = new Map();
  const newLogs = [];
  let scanned = 0;
  let actions = 0;

  for (const tab of tabs) {
    if (!tab.id || !isGeminiConversationUrl(tab.url)) continue;
    scanned += 1;
    const tabKey = String(tab.id);
    const convId = extractConversationId(tab.url);

    let inspectRes = null;
    try {
      if (!tab.discarded) {
        inspectRes = await sendTabMessageWithInject(tab.id, {
          type: 'MCP_INSPECT',
          autoApprove: settings.autoApprove,
          mentionName: settings.mentionName,
        });
      }
    } catch {
      inspectRes = null;
    }

    const accountEmail = String(inspectRes?.state?.accountEmail || '').trim().toLowerCase();
    const hasDraft = Boolean(inspectRes?.state?.hasDraft);
    const foregroundVisible = typeof inspectRes?.state?.foregroundVisible === 'boolean'
      ? inspectRes.state.foregroundVisible
      : null;

    // Register with local bridge for headless auto-resume & handoff status
    const reg = await registerTabWithBridge(tab, settings, {
      accountEmail,
      hasDraft,
      foregroundVisible,
      resetBackoff: Boolean(inspectRes?.approved),
    });

    if (reg) {
      if (reg.default_lock_model) {
        await maybeApplyServerDefaultLockModel(reg.default_lock_model);
      }
      const bState = buildBridgeStateFromReg(reg, initialBridgeStates[tabKey] || {});
      bridgeUpdates.set(tabKey, bState);
      if (!tab.discarded) {
        chrome.tabs.sendMessage(tab.id, { type: 'MCP_BRIDGE_STATE', bridgeState: bState }).catch(() => {});
      }
    }

    const activeBridge = bridgeUpdates.get(tabKey) || initialBridgeStates[tabKey] || {};
    const prevRec = initialRecords[tabKey] || {};

    // If tab is discarded/unresponsive and headless fallback is enabled, delegate to headless daemon (cooldown-gated)
    if (!inspectRes?.ok) {
      const nowMs = Date.now();
      const cooldownMs = Math.max(10_000, Number(settings.cooldownSec || 25) * 1000);
      const lastFallbackAt = Number(prevRec.lastFallbackAt || 0);
      if (
        !activeBridge.delegateManaged
        && activeBridge.headlessPhase !== 'running'
        && activeBridge.watcherEnabled !== false
        && settings.headlessFallback
        && settings.autoResume
        && (nowMs - lastFallbackAt >= cooldownMs)
      ) {
        const trig = await triggerHeadlessFallback(tab, settings, accountEmail);
        const outcome = describeTriggerOutcome(trig);
        if (outcome.ok) {
          updates.set(tabKey, { ...prevRec, lastFallbackAt: nowMs });
          actions += 1;
          newLogs.push({
            convId,
            action: 'headless',
            detail: `${outcome.detail} (tab frozen/discarded)`,
          });
        } else if (outcome.reason === 'already_resumed' || outcome.reason === 'in_progress' || outcome.reason === 'cooldown') {
          updates.set(tabKey, { ...prevRec, lastFallbackAt: nowMs });
        } else if (outcome.reason === 'model_lock_blocked') {
          newLogs.push({ convId, action: 'blocked', detail: outcome.detail });
        }
      }
      continue;
    }

    if (inspectRes.approved) {
      actions += 1;
      newLogs.push({
        convId,
        action: 'approved',
        detail: 'Auto-approved MCP tool confirmation',
      });
      continue;
    }

    const mergedState = {
      ...inspectRes.state,
      delegateManaged: Boolean(activeBridge.delegateManaged),
      headlessPhase: String(activeBridge.headlessPhase || ''),
    };
    const decision = decideTabResume(mergedState, prevRec, settings, Date.now());

    if (!decision.resume) {
      if (decision.nextRecord !== prevRec) {
        updates.set(tabKey, decision.nextRecord);
      }
      continue;
    }

    // Backgrounded tab + headless fallback enabled -> hand off cleanly to headless Chrome worker
    if (!tab.active && settings.headlessFallback && activeBridge.watcherEnabled !== false) {
      const trig = await triggerHeadlessFallback(tab, settings, accountEmail);
      const outcome = describeTriggerOutcome(trig);
      if (outcome.ok || outcome.reason === 'already_resumed' || outcome.reason === 'in_progress') {
        updates.set(tabKey, decision.nextRecord);
        if (outcome.ok) actions += 1;
        newLogs.push({
          convId,
          action: outcome.ok ? 'headless' : 'skipped',
          detail: outcome.detail,
        });
        continue;
      }
      if (outcome.reason === 'model_lock_blocked') {
        newLogs.push({ convId, action: 'blocked', detail: outcome.detail });
        continue;
      }
    }

    // Acquire foreground lease from bridge before submitting (if bridge is online)
    const leasePayload = {
      url: tab.url,
      action: 'acquire',
      source: 'chrome_mv3_extension',
      lock_model: resolveBridgeLockModel(settings),
    };
    if (accountEmail) leasePayload.account_email = accountEmail;
    const lease = await bridgePost('/activity/watcher/lease', leasePayload);
    if (lease && lease.ok === false) {
      continue;
    }
    const leaseId = String(lease?.lease_id || '');
    let sent = false;

    const promptText = buildResumePrompt(settings);
    try {
      const submitRes = await sendTabMessageWithInject(tab.id, {
        type: 'MCP_SUBMIT_RESUME',
        promptText,
        expectedTurnHash: String(inspectRes.state?.lastTurnHash || ''),
        lockModel: settings.modelLockEnabled ? settings.modelLockTarget : '',
      });
      if (submitRes?.ok) {
        sent = true;
        updates.set(tabKey, decision.nextRecord);
        actions += 1;
        newLogs.push({
          convId,
          action: 'resumed',
          detail: `Sent "${promptText}"`,
        });
      }
    } catch (err) {
      console.warn('[MCP MV3] Submit failed for tab:', tabKey, err);
    } finally {
      if (leaseId) {
        await bridgePost('/activity/watcher/lease', {
          url: tab.url,
          action: 'release',
          lease_id: leaseId,
          sent,
        });
      }
    }
  }

  await serializeStorage(async () => {
    const { tabRecords, activityLog, bridgeStates } = await loadSessionState();
    const stillOpenTabs = await chrome.tabs.query({ url: 'https://gemini.google.com/*' });
    const openNow = new Set(stillOpenTabs.map((t) => String(t.id || '')));
    for (const [k, rec] of updates.entries()) {
      if (openNow.has(k) && liveTabIds.has(k)) {
        const cur = tabRecords[k];
        if (cur && Number(cur.resetAt || 0) > Number(rec.resetAt || 0)) {
          tabRecords[k] = {
            ...rec,
            attemptsOnTurn: cur.attemptsOnTurn,
            lastActionAt: cur.lastActionAt,
            lastFallbackAt: cur.lastFallbackAt,
            resetAt: cur.resetAt,
          };
        } else {
          tabRecords[k] = rec;
        }
      }
    }
    for (const [k, bs] of bridgeUpdates.entries()) {
      if (openNow.has(k) && liveTabIds.has(k)) bridgeStates[k] = bs;
    }
    let mergedLog = activityLog;
    for (const entry of newLogs) {
      mergedLog = appendLog(mergedLog, entry);
    }
    await saveSessionState(tabRecords, mergedLog, bridgeStates);
  });

  return { ok: true, scanned, actions };
}

function scanGeminiTabs() {
  if (inFlightScan) return inFlightScan;
  inFlightScan = runScanOnce().finally(() => {
    inFlightScan = null;
  });
  return inFlightScan;
}

async function handleOneClickHandoff({ currentUrl = '', title = '', inPlace = false, senderTabId = null } = {}) {
  const prep = await bridgePost('/activity/watcher/handoff_prepare', { title: String(title || '') });
  if (prep && prep.default_lock_model) {
    await maybeApplyServerDefaultLockModel(prep.default_lock_model);
  }
  const targetUrl = buildNewChatUrl(currentUrl);
  const payload = { ts: Date.now(), prompt: DEFAULT_HANDOFF_PROMPT };

  if (inPlace && senderTabId) {
    await chrome.storage.local.set({ [`pendingHandoffTab_${senderTabId}`]: payload });
    await chrome.tabs.update(senderTabId, { url: targetUrl });
    return { ok: true, tabId: senderTabId, url: targetUrl, bridgePrepared: Boolean(prep) };
  }

  const created = await chrome.tabs.create({ url: targetUrl, active: true });
  if (created?.id) {
    await chrome.storage.local.set({ [`pendingHandoffTab_${created.id}`]: payload });
  }
  return { ok: true, tabId: created?.id || null, url: targetUrl, bridgePrepared: Boolean(prep) };
}

async function consumePendingHandoff(tabId) {
  if (!tabId) return null;
  const key = `pendingHandoffTab_${tabId}`;
  const data = await chrome.storage.local.get(key);
  const rec = data?.[key];
  if (!rec) return null;
  await chrome.storage.local.remove(key);
  if (!rec.ts || Date.now() - Number(rec.ts) > HANDOFF_TTL_MS) return null;
  return rec;
}

chrome.runtime.onInstalled.addListener(async () => {
  try {
    const settings = await loadSettings();
    await chrome.storage.local.set({ settings });
    await ensureAlarm(settings);
    await syncBridgeDefaults();
  } catch (err) {
    console.warn('[MCP MV3] onInstalled init failed:', err);
  }
});

chrome.runtime.onStartup.addListener(async () => {
  try {
    const settings = await loadSettings();
    await ensureAlarm(settings);
    await syncBridgeDefaults();
  } catch (err) {
    console.warn('[MCP MV3] onStartup init failed:', err);
  }
});

chrome.storage.onChanged.addListener(async (changes, area) => {
  try {
    if (area === 'local' && changes.settings?.newValue) {
      await ensureAlarm(normalizeSettings(changes.settings.newValue));
    }
  } catch (err) {
    console.warn('[MCP MV3] storage.onChanged handler failed:', err);
  }
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_NAME) {
    scanGeminiTabs().catch((err) => {
      console.warn('[MCP MV3] Alarm scan failed:', err);
    });
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  const key = String(tabId);
  chrome.storage.local.remove(`pendingHandoffTab_${tabId}`).catch(() => {});
  serializeStorage(async () => {
    const { tabRecords, activityLog, bridgeStates } = await loadSessionState();
    let changed = false;
    if (key in tabRecords) {
      delete tabRecords[key];
      changed = true;
    }
    if (key in bridgeStates) {
      delete bridgeStates[key];
      changed = true;
    }
    if (changed) {
      await saveSessionState(tabRecords, activityLog, bridgeStates);
    }
  }).catch((err) => {
    console.warn('[MCP MV3] Tab cleanup failed:', err);
  });
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (sender && sender.id && sender.id !== chrome.runtime.id) {
    return false;
  }
  if (!msg || typeof msg !== 'object') return false;

  // Content-script safe bridge actions (only from verified Gemini tabs)
  if (sender && sender.tab) {
    const tabUrl = String(sender.tab.url || '');
    if (!tabUrl.startsWith('https://gemini.google.com/')) {
      return false;
    }
    if (msg.type === 'MCP_PATCH_SETTINGS' && msg.patch && typeof msg.patch === 'object') {
      patchSettingsAtomically(msg.patch)
        .then((settings) => sendResponse({ ok: true, settings }))
        .catch(() => sendResponse({ ok: false }));
      return true;
    }
    if (msg.type === 'MCP_HANDOFF_NEW_WINDOW') {
      handleOneClickHandoff({
        currentUrl: tabUrl,
        title: msg.title || sender.tab.title || '',
        inPlace: Boolean(msg.inPlace),
        senderTabId: sender.tab.id,
      })
        .then((res) => sendResponse(res))
        .catch((err) => sendResponse({ ok: false, error: String(err?.message || err) }));
      return true;
    }
    if (msg.type === 'MCP_CONSUME_HANDOFF') {
      consumePendingHandoff(sender.tab.id)
        .then((rec) => sendResponse({ ok: true, pending: rec }))
        .catch(() => sendResponse({ ok: false, pending: null }));
      return true;
    }
    if (msg.type === 'MCP_TRIGGER_HEADLESS') {
      loadSettings()
        .then((settings) => triggerHeadlessFallback(sender.tab, settings, String(msg.accountEmail || '')))
        .then((res) => sendResponse({ ok: Boolean(res?.ok), data: res, outcome: describeTriggerOutcome(res) }))
        .catch((err) => sendResponse({ ok: false, error: String(err?.message || err) }));
      return true;
    }
    if (msg.type === 'MCP_PAGE_SYNC') {
      loadSettings()
        .then((settings) => registerTabWithBridge(sender.tab, settings, {
          accountEmail: String(msg.accountEmail || ''),
          hasDraft: Boolean(msg.hasDraft),
          foregroundVisible: typeof msg.foregroundVisible === 'boolean' ? msg.foregroundVisible : null,
          resetBackoff: Boolean(msg.resetBackoff),
        }))
        .then(async (reg) => {
          if (reg) {
            if (reg.default_lock_model) {
              await maybeApplyServerDefaultLockModel(reg.default_lock_model);
            }
            const tabKey = String(sender.tab.id);
            let mergedBridgeState = null;
            await serializeStorage(async () => {
              const { tabRecords, activityLog, bridgeStates } = await loadSessionState();
              mergedBridgeState = buildBridgeStateFromReg(reg, bridgeStates[tabKey] || {});
              bridgeStates[tabKey] = mergedBridgeState;
              await saveSessionState(tabRecords, activityLog, bridgeStates);
            });
            sendResponse({ ok: true, bridgeState: mergedBridgeState });
            return;
          }
          sendResponse({ ok: false, bridgeState: null });
        })
        .catch(() => sendResponse({ ok: false, bridgeState: null }));
      return true;
    }
    if (msg.type === 'MCP_RESET_BACKOFF') {
      const tabKey = String(sender.tab.id);
      Promise.all([
        serializeStorage(async () => {
          const { tabRecords, activityLog, bridgeStates } = await loadSessionState();
          if (tabKey in tabRecords) {
            tabRecords[tabKey] = {
              ...tabRecords[tabKey],
              attemptsOnTurn: 0,
              lastActionAt: 0,
              lastFallbackAt: 0,
              resetAt: Date.now(),
            };
            await saveSessionState(tabRecords, activityLog, bridgeStates);
          }
        }),
        loadSettings().then((settings) => registerTabWithBridge(sender.tab, settings, {
          accountEmail: String(msg.accountEmail || ''),
          hasDraft: Boolean(msg.hasDraft),
          resetBackoff: true,
        })),
      ])
        .then(() => sendResponse({ ok: true }))
        .catch(() => sendResponse({ ok: false }));
      return true;
    }
    if (msg.type === 'MCP_FOREGROUND_TICK') {
      scanGeminiTabs()
        .then((res) => sendResponse(res))
        .catch((err) => sendResponse({ ok: false, error: String(err?.message || err) }));
      return true;
    }
    if (msg.type === 'MCP_GET_BRIDGE_STATE') {
      loadSessionState()
        .then(({ bridgeStates }) => sendResponse({ ok: true, bridgeState: bridgeStates[String(sender.tab.id)] || null }))
        .catch(() => sendResponse({ ok: false, bridgeState: null }));
      return true;
    }
    return false;
  }

  // Extension UI pages (popup)
  if (msg.type === 'MCP_SCAN_NOW') {
    scanGeminiTabs()
      .then((res) => sendResponse(res))
      .catch((err) => sendResponse({ ok: false, error: String(err?.message || err) }));
    return true;
  }
  if (msg.type === 'MCP_HANDOFF_NEW_WINDOW') {
    chrome.tabs.query({ active: true, currentWindow: true }).then((tabs) => {
      const cur = tabs[0];
      return handleOneClickHandoff({
        currentUrl: cur?.url || 'https://gemini.google.com/app',
        title: cur?.title || '',
        inPlace: Boolean(msg.inPlace),
        senderTabId: cur?.id || null,
      });
    })
      .then((res) => sendResponse(res))
      .catch((err) => sendResponse({ ok: false, error: String(err?.message || err) }));
    return true;
  }
  return false;
});
