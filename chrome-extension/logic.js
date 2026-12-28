/**
 * Pure decision & validation logic for Web AI Local MCP Chrome MV3 extension.
 * Kept DOM-free and Chrome-API-free so it can be unit-tested directly in Node.
 */

export const SENTINEL = '[NEED_MCP_RESUME]';
export const ALARM_NAME = 'mcp-gemini-tick';

export const DEFAULT_SETTINGS = Object.freeze({
  enabled: true,
  autoApprove: true,
  autoResume: true,
  autoMention: true,
  mentionName: 'Web AI Local MCP',
  resumeText: '继续',
  cooldownSec: 25,
  maxConsecutiveAttempts: 5,
  pollIntervalMin: 0.5,
});

const CONV_PATH_RE = /^\/(?:u\/\d+\/)?app\/([A-Za-z0-9_-]{4,128})(?:\/|$)/;

function finiteOrDefault(val, fallback) {
  if (val === '' || val === null || val === undefined) return fallback;
  const n = Number(val);
  return Number.isFinite(n) ? n : fallback;
}

/**
 * Normalize user settings with safe bounds.
 */
export function normalizeSettings(raw = {}) {
  const src = raw && typeof raw === 'object' ? raw : {};
  const cooldownSec = Math.min(300, Math.max(10, finiteOrDefault(src.cooldownSec, DEFAULT_SETTINGS.cooldownSec)));
  const maxConsecutiveAttempts = Math.min(20, Math.max(1, finiteOrDefault(src.maxConsecutiveAttempts, DEFAULT_SETTINGS.maxConsecutiveAttempts)));
  const pollIntervalMin = Math.min(10, Math.max(0.5, finiteOrDefault(src.pollIntervalMin, DEFAULT_SETTINGS.pollIntervalMin)));
  const mentionName = String(src.mentionName ?? DEFAULT_SETTINGS.mentionName).trim().slice(0, 80);
  const resumeText = String(src.resumeText ?? DEFAULT_SETTINGS.resumeText).trim().slice(0, 120) || DEFAULT_SETTINGS.resumeText;
  return {
    enabled: src.enabled !== false,
    autoApprove: src.autoApprove !== false,
    autoResume: src.autoResume !== false,
    autoMention: src.autoMention !== false,
    mentionName,
    resumeText,
    cooldownSec,
    maxConsecutiveAttempts,
    pollIntervalMin,
  };
}

/**
 * Strictly validate that a tab URL is a Gemini Web conversation page.
 */
export function isGeminiConversationUrl(rawUrl) {
  const clean = String(rawUrl || '').trim();
  if (!clean) return false;
  let parsed;
  try {
    parsed = new URL(clean);
  } catch {
    return false;
  }
  if (parsed.protocol !== 'https:' || parsed.hostname.toLowerCase() !== 'gemini.google.com') {
    return false;
  }
  if (parsed.username !== '' || parsed.password !== '' || parsed.port !== '') {
    return false;
  }
  return CONV_PATH_RE.test(parsed.pathname);
}

/**
 * Extract conversation ID from a validated Gemini conversation URL.
 */
export function extractConversationId(rawUrl) {
  if (!isGeminiConversationUrl(rawUrl)) return '';
  const parsed = new URL(rawUrl);
  const m = parsed.pathname.match(CONV_PATH_RE);
  return m ? m[1] : '';
}

/**
 * Build the resume prompt string injected into the Gemini composer.
 */
export function buildResumePrompt(settings = DEFAULT_SETTINGS) {
  const norm = normalizeSettings(settings);
  if (!norm.mentionName) return norm.resumeText;
  return `@${norm.mentionName} ${norm.resumeText}`.trim();
}

/**
 * Decide whether a tab should be auto-resumed right now.
 *
 * @param {object} pageState - Snapshot from content script
 * @param {object} tabRecord - Previous per-tab state stored in session storage
 * @param {object} settings - Normalized settings
 * @param {number} nowMs - Current timestamp in ms
 * @returns {{ resume: boolean, reason: string, nextRecord: object }}
 */
export function decideTabResume(pageState, tabRecord = {}, settings = DEFAULT_SETTINGS, nowMs = Date.now()) {
  const cfg = normalizeSettings(settings);
  const prev = tabRecord && typeof tabRecord === 'object' ? tabRecord : {};
  const turnHash = String(pageState?.lastTurnHash || '');
  const sameTurn = Boolean(turnHash && prev.lastResumedTurnHash === turnHash);
  const prevAttempts = sameTurn ? Number(prev.attemptsOnTurn || 0) : 0;

  if (!cfg.enabled || !cfg.autoResume) {
    return { resume: false, reason: 'disabled', nextRecord: prev };
  }
  if (pageState?.needsLogin) {
    return { resume: false, reason: 'needs_login', nextRecord: prev };
  }
  if (pageState?.generating) {
    return { resume: false, reason: 'generating', nextRecord: prev };
  }
  if (!pageState?.composerFound) {
    return { resume: false, reason: 'no_composer', nextRecord: prev };
  }
  if (pageState?.hasDraft) {
    return { resume: false, reason: 'user_draft_present', nextRecord: prev };
  }
  if (!pageState?.hasSentinel) {
    return {
      resume: false,
      reason: 'no_sentinel',
      nextRecord: { ...prev, lastSeenTurnHash: turnHash },
    };
  }
  if (sameTurn && prevAttempts >= cfg.maxConsecutiveAttempts) {
    return { resume: false, reason: 'max_attempts_reached', nextRecord: prev };
  }
  const lastActionAt = Number(prev.lastActionAt || 0);
  if (lastActionAt > 0 && nowMs - lastActionAt < cfg.cooldownSec * 1000) {
    return { resume: false, reason: 'cooldown', nextRecord: prev };
  }

  return {
    resume: true,
    reason: 'sentinel_ready',
    nextRecord: {
      lastActionAt: nowMs,
      lastResumedTurnHash: turnHash,
      attemptsOnTurn: prevAttempts + 1,
    },
  };
}
