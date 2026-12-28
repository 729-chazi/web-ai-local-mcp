import { DEFAULT_SETTINGS, normalizeSettings } from './logic.js';

const elEnabled = document.getElementById('enabled');
const elAutoApprove = document.getElementById('autoApprove');
const elAutoMention = document.getElementById('autoMention');
const elAutoResume = document.getElementById('autoResume');
const elCooldownSec = document.getElementById('cooldownSec');
const elScanBtn = document.getElementById('scanBtn');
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
  elCooldownSec.value = String(cfg.cooldownSec);

  const store = chrome.storage.session || chrome.storage.local;
  const { activityLog = [] } = await store.get('activityLog');
  renderLog(activityLog);
}

async function persistUI() {
  const { settings } = await chrome.storage.local.get('settings');
  const next = normalizeSettings({
    ...(settings || DEFAULT_SETTINGS),
    enabled: elEnabled.checked,
    autoApprove: elAutoApprove.checked,
    autoMention: elAutoMention.checked,
    autoResume: elAutoResume.checked,
    cooldownSec: Number(elCooldownSec.value),
  });
  await chrome.storage.local.set({ settings: next });
  elStatus.textContent = 'Settings saved.';
}

for (const input of [elEnabled, elAutoApprove, elAutoMention, elAutoResume, elCooldownSec]) {
  input.addEventListener('change', () => {
    persistUI().catch(() => {});
  });
}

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

loadUI().catch(() => {});
