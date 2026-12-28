import { DEFAULT_SETTINGS, normalizeSettings } from './logic.js';

const elEnabled = document.getElementById('enabled');
const elAutoApprove = document.getElementById('autoApprove');
const elAutoMention = document.getElementById('autoMention');
const elAutoResume = document.getElementById('autoResume');
const elHeadlessFallback = document.getElementById('headlessFallback');
const elModelLockEnabled = document.getElementById('modelLockEnabled');
const elModelLockTarget = document.getElementById('modelLockTarget');
const elShowFloatingBar = document.getElementById('showFloatingBar');
const elCooldownSec = document.getElementById('cooldownSec');
const elScanBtn = document.getElementById('scanBtn');
const elHandoffBtn = document.getElementById('handoffBtn');
const elStatus = document.getElementById('status');
const elLogList = document.getElementById('logList');

function renderLog(entries = []) {
  elLogList.textContent = '';
  if (!Array.isArray(entries) || entries.length === 0) {
    const li = document.createElement('li');
    li.className = 'empty';
    li.textContent = 'No actions yet in this session.';
    elLogList.appendChild(li);
    return;
  }
  for (const item of entries.slice(0, 6)) {
    const li = document.createElement('li');
    const time = item.at ? new Date(item.at).toLocaleTimeString() : '';
    const conv = item.convId ? `[${String(item.convId).slice(0, 8)}] ` : '';
    li.textContent = `${time} ${conv}${item.action || ''}: ${item.detail || ''}`.trim();
    elLogList.appendChild(li);
  }
}

async function loadUI() {
  const { settings } = await chrome.storage.local.get('settings');
  const cfg = normalizeSettings(settings || DEFAULT_SETTINGS);
  elEnabled.checked = cfg.enabled;
  elAutoApprove.checked = cfg.autoApprove;
  elAutoMention.checked = cfg.autoMention;
  elAutoResume.checked = cfg.autoResume;
  elHeadlessFallback.checked = cfg.headlessFallback;
  elModelLockEnabled.checked = cfg.modelLockEnabled;
  elModelLockTarget.value = cfg.modelLockTarget;
  elShowFloatingBar.checked = cfg.showFloatingBar;
  elCooldownSec.value = String(cfg.cooldownSec);

  const store = chrome.storage.session || chrome.storage.local;
  const { activityLog = [] } = await store.get('activityLog');
  renderLog(activityLog);
}

async function persistUI(markCustomModel = false) {
  const { settings } = await chrome.storage.local.get('settings');
  const prev = settings || DEFAULT_SETTINGS;
  const next = normalizeSettings({
    ...prev,
    enabled: elEnabled.checked,
    autoApprove: elAutoApprove.checked,
    autoMention: elAutoMention.checked,
    autoResume: elAutoResume.checked,
    headlessFallback: elHeadlessFallback.checked,
    modelLockEnabled: elModelLockEnabled.checked,
    modelLockTarget: elModelLockTarget.value.trim() || prev.modelLockTarget,
    modelLockUserCustomized: markCustomModel ? true : Boolean(prev.modelLockUserCustomized),
    showFloatingBar: elShowFloatingBar.checked,
    cooldownSec: Number(elCooldownSec.value),
  });
  await chrome.storage.local.set({ settings: next });
  elStatus.textContent = 'Settings saved.';
}

for (const input of [
  elEnabled,
  elAutoApprove,
  elAutoMention,
  elAutoResume,
  elHeadlessFallback,
  elModelLockEnabled,
  elShowFloatingBar,
  elCooldownSec,
]) {
  input.addEventListener('change', () => {
    persistUI(false).catch(() => {});
  });
}

elModelLockTarget.addEventListener('change', () => {
  persistUI(true).catch(() => {});
});

elScanBtn.addEventListener('click', async () => {
  elScanBtn.disabled = true;
  elStatus.textContent = 'Scanning Gemini tabs...';
  try {
    const res = await chrome.runtime.sendMessage({ type: 'MCP_SCAN_NOW' });
    if (res?.ok) {
      elStatus.textContent = `Scanned ${res.scanned} tab(s), ${res.actions} action(s).`;
    } else {
      elStatus.textContent = `Scan failed: ${res?.error || 'unknown error'}`;
    }
    await loadUI();
  } catch (err) {
    elStatus.textContent = `Error: ${String(err?.message || err)}`;
  } finally {
    elScanBtn.disabled = false;
  }
});

elHandoffBtn.addEventListener('click', async () => {
  elHandoffBtn.disabled = true;
  elStatus.textContent = 'Preparing new-window handoff...';
  try {
    const res = await chrome.runtime.sendMessage({ type: 'MCP_HANDOFF_NEW_WINDOW' });
    elStatus.textContent = res?.ok ? 'Opened new Gemini window.' : `Handoff failed: ${res?.error || 'unknown'}`;
  } catch (err) {
    elStatus.textContent = `Error: ${String(err?.message || err)}`;
  } finally {
    elHandoffBtn.disabled = false;
  }
});

loadUI().catch(() => {});
