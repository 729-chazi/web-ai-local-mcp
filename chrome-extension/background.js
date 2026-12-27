/**
 * Manifest V3 Service Worker for Web AI Local MCP — Gemini Helper.
 *
 * Uses `chrome.alarms` + `chrome.tabs` + `chrome.scripting` so ordinary Gemini
 * conversations continue auto-approving and auto-resuming inside your real Chrome
 * window even when tabs are backgrounded or occluded — eliminating the need to
 * launch a second competing headless Chrome for ordinary chats.
 */

import {
  ALARM_NAME,
  DEFAULT_SETTINGS,
  buildResumePrompt,
  decideTabResume,
  extractConversationId,
  isGeminiConversationUrl,
  normalizeSettings,
} from './logic.js';

const MAX_LOG_ENTRIES = 12;

let inFlightScan = null;
let storageQueue = Promise.resolve();

function serializeStorage(fn) {
  const run = storageQueue.catch(() => {}).then(fn);
  storageQueue = run.catch(() => {});
  return run;
}

async function loadSettings() {
  const { settings } = await chrome.storage.local.get('settings');
  return normalizeSettings(settings || DEFAULT_SETTINGS);
}

async function loadSessionState() {
  const store = chrome.storage.session || chrome.storage.local;
  const { tabRecords = {}, activityLog = [] } = await store.get(['tabRecords', 'activityLog']);
  return { tabRecords, activityLog };
}

async function saveSessionState(tabRecords, activityLog) {
  const store = chrome.storage.session || chrome.storage.local;
  await store.set({
    tabRecords,
    activityLog: activityLog.slice(0, MAX_LOG_ENTRIES),
  });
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
    // Tab was likely opened before extension install/reload — inject content.js once and retry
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

async function runScanOnce() {
  const settings = await loadSettings();
  if (!settings.enabled) {
    return { ok: true, scanned: 0, actions: 0, skipped: 'disabled' };
  }

  const tabs = await chrome.tabs.query({ url: 'https://gemini.google.com/*' });
  const liveTabIds = new Set(tabs.map((t) => String(t.id || '')));
  const { tabRecords: initialRecords } = await serializeStorage(() => loadSessionState());

  const updates = new Map();
  const newLogs = [];
  let scanned = 0;
  let actions = 0;

  for (const tab of tabs) {
    if (!tab.id || !isGeminiConversationUrl(tab.url)) continue;
    scanned += 1;
    const tabKey = String(tab.id);
    const convId = extractConversationId(tab.url);

    try {
      const inspectRes = await sendTabMessageWithInject(tab.id, {
        type: 'MCP_INSPECT',
        autoApprove: settings.autoApprove,
        mentionName: settings.mentionName,
      });
      if (!inspectRes?.ok) continue;

      if (inspectRes.approved) {
        actions += 1;
        newLogs.push({
          convId,
          action: 'approved',
          detail: 'Auto-approved MCP tool confirmation',
        });
        continue;
      }

      const prevRec = initialRecords[tabKey] || {};
      const decision = decideTabResume(
        inspectRes.state,
        prevRec,
        settings,
        Date.now()
      );

      if (!decision.resume) {
        if (decision.nextRecord !== prevRec) {
          updates.set(tabKey, decision.nextRecord);
        }
        continue;
      }

      const promptText = buildResumePrompt(settings);
      const submitRes = await sendTabMessageWithInject(tab.id, {
        type: 'MCP_SUBMIT_RESUME',
        promptText,
        expectedTurnHash: String(inspectRes.state?.lastTurnHash || ''),
      });
      // Only commit cooldown/attempt increment when submit actually succeeded
      if (submitRes?.ok) {
        updates.set(tabKey, decision.nextRecord);
        actions += 1;
        newLogs.push({
          convId,
          action: 'resumed',
          detail: `Sent "${promptText}"`,
        });
      }
    } catch (err) {
      console.warn('[MCP MV3] Skipping tab due to transient error:', tabKey, err);
    }
  }

  // Merge updates atomically on top of latest storage so tabs removed mid-scan are never resurrected
  await serializeStorage(async () => {
    const { tabRecords, activityLog } = await loadSessionState();
    const stillOpenTabs = await chrome.tabs.query({ url: 'https://gemini.google.com/*' });
    const openNow = new Set(stillOpenTabs.map((t) => String(t.id || '')));
    for (const [k, rec] of updates.entries()) {
      if (openNow.has(k) && liveTabIds.has(k)) {
        tabRecords[k] = rec;
      }
    }
    let mergedLog = activityLog;
    for (const entry of newLogs) {
      mergedLog = appendLog(mergedLog, entry);
    }
    await saveSessionState(tabRecords, mergedLog);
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

chrome.runtime.onInstalled.addListener(async () => {
  const settings = await loadSettings();
  await chrome.storage.local.set({ settings });
  await ensureAlarm(settings);
});

chrome.runtime.onStartup.addListener(async () => {
  const settings = await loadSettings();
  await ensureAlarm(settings);
});

chrome.storage.onChanged.addListener(async (changes, area) => {
  if (area === 'local' && changes.settings?.newValue) {
    await ensureAlarm(normalizeSettings(changes.settings.newValue));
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
  serializeStorage(async () => {
    const { tabRecords, activityLog } = await loadSessionState();
    const key = String(tabId);
    if (key in tabRecords) {
      delete tabRecords[key];
      await saveSessionState(tabRecords, activityLog);
    }
  }).catch((err) => {
    console.warn('[MCP MV3] Tab cleanup failed:', err);
  });
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (sender && sender.id && sender.id !== chrome.runtime.id) {
    return false;
  }
  // Only allow extension UI pages (popup), never content scripts in web tabs
  if (sender && sender.tab) {
    return false;
  }
  if (msg?.type === 'MCP_SCAN_NOW') {
    scanGeminiTabs()
      .then((res) => sendResponse(res))
      .catch((err) => sendResponse({ ok: false, error: String(err?.message || err) }));
    return true;
  }
  return false;
});
