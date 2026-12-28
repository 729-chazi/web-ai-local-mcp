/**
 * Pure decision, parsing, and safety-guard logic for Web AI Local MCP Chrome MV3 extension.
 * Kept DOM-free and Chrome-API-free so it can be unit-tested directly in Node.
 */

export const SENTINEL = '[NEED_MCP_RESUME]';
export const ALARM_NAME = 'mcp-gemini-tick';
export const LOCAL_BRIDGE_ORIGIN = 'http://127.0.0.1:8765';

export const DEFAULT_SETTINGS = Object.freeze({
  enabled: true,
  autoApprove: true,
  autoResume: true,
  autoMention: true,
  modelLockEnabled: true,
  modelLockTarget: 'Pro 高',
  modelLockUserCustomized: false,
  headlessFallback: true,
  showFloatingBar: true,
  mentionName: 'Web AI Local MCP',
  resumeText: '继续',
  cooldownSec: 25,
  maxConsecutiveAttempts: 5,
  pollIntervalMin: 0.5,
});

const CONV_PATH_RE = /^\/(?:u\/\d+\/)?app\/([A-Za-z0-9_-]{4,128})(?:\/|$)/;
const APPROVE_ALWAYS_RE = /^(始终允许|总是允许|一律允许|always\s+allow(?:\s+for\s+this\s+chat|\s+always)?|allow\s+always)$/i;
const APPROVE_ONCE_RE = /^(允许一次|仅允许一次|本次允许|allow\s+once|allow\s+this\s+time)$/i;
const APPROVE_PLAIN_RE = /^(允许|同意|allow|approve)$/i;
const APPROVE_NEGATIVE_RE = /(deny|don't\s+allow|do\s+not\s+allow|decline|reject|cancel|block|disallow|不允许|拒绝|取消|暂不|阻止)/i;
const REJECT_SIBLING_RE = /^(cancel|deny|decline|reject|don't\s+allow|do\s+not\s+allow|no|close|取消|拒绝|不允许|暂不|关闭)$/i;
const BLOCKER_PROMPT_RE = /(请先确认|需要你(?:亲自|手动)|人工介入|需要人工|请手动登录|验证码|captcha|2fa|two-factor|please confirm before|need your confirmation|cannot proceed without your)/i;
const EXPLICIT_RESUME_PROMPT_RE = /(请回复[「"'“]?继续[」"'”]?|回复[「"'“]?继续[」"'”]?以继续|reply\s+["']?continue["']?\s+to\s+resume|please\s+send\s+["']?continue["']?)/i;
const UNMOUNTED_MCP_RE = /(未挂载|没有挂载|无法调用|需要重新挂载|自动唤醒回合).{0,24}(本地工具|本地\s*mcp|web\s*ai\s*local\s*mcp)|(本地工具|本地\s*mcp|web\s*ai\s*local\s*mcp).{0,24}(未挂载|没有挂载|未连接|无法调用)/i;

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
  const modelLockTarget = String(src.modelLockTarget ?? DEFAULT_SETTINGS.modelLockTarget).trim().slice(0, 60) || DEFAULT_SETTINGS.modelLockTarget;
  return {
    enabled: src.enabled !== false,
    autoApprove: src.autoApprove !== false,
    autoResume: src.autoResume !== false,
    autoMention: src.autoMention !== false,
    modelLockEnabled: src.modelLockEnabled !== false,
    modelLockTarget,
    modelLockUserCustomized: Boolean(src.modelLockUserCustomized),
    headlessFallback: src.headlessFallback !== false,
    showFloatingBar: src.showFloatingBar !== false,
    mentionName,
    resumeText,
    cooldownSec,
    maxConsecutiveAttempts,
    pollIntervalMin,
  };
}

/**
 * Parse a model lock target such as `"Pro 高"`, `"Flash"`, `"Pro"`, or `"Auto"`.
 */
export function parseModelTarget(raw) {
  const full = String(raw || '').trim();
  if (!full || /^(auto|off|default)$/i.test(full)) {
    return { full: '', baseModel: '', thinkingLevel: '', levelAliases: [] };
  }
  const m = full.match(/^(.*?)\s+(高|中|低|high|medium|low)$/i);
  if (!m) {
    return { full, baseModel: full, thinkingLevel: '', levelAliases: [] };
  }
  const baseModel = m[1].trim();
  const lvl = m[2].toLowerCase();
  const map = {
    高: ['高', 'high'],
    high: ['高', 'high'],
    中: ['中', 'medium'],
    medium: ['中', 'medium'],
    低: ['低', 'low'],
    low: ['低', 'low'],
  };
  return {
    full,
    baseModel,
    thinkingLevel: lvl,
    levelAliases: map[lvl] || [lvl],
  };
}

/**
 * Classify a permission button label into priority tiers:
 * 1 = Always allow, 2 = Allow once, 3 = Plain allow/approve, 0 = not an approve button.
 */
export function classifyApproveLabel(label) {
  const clean = String(label || '').replace(/\s+/g, ' ').trim();
  if (!clean || APPROVE_NEGATIVE_RE.test(clean)) return 0;
  if (APPROVE_ALWAYS_RE.test(clean)) return 1;
  if (APPROVE_ONCE_RE.test(clean)) return 2;
  if (APPROVE_PLAIN_RE.test(clean)) return 3;
  return 0;
}

export function isRejectSiblingLabel(label) {
  const clean = String(label || '').replace(/\s+/g, ' ').trim();
  return Boolean(clean && REJECT_SIBLING_RE.test(clean));
}

/**
 * Detect standalone `[NEED_MCP_RESUME]` in the last 5 non-empty lines (stripping Markdown
 * decorators) or explicit/unmounted-MCP fallback phrases, while blocking real user-action prompts.
 */
export function hasStandaloneSentinel(nonCodeText) {
  const text = String(nonCodeText || '').trim();
  if (!text) return false;
  const lines = text
    .split(/\r?\n/)
    .map((l) => l.replace(/^[>*_~`•\-\s]+|[>*_~`•\-\s]+$/g, '').trim())
    .filter(Boolean);
  const tail = lines.slice(-5);
  if (tail.some((l) => l === SENTINEL)) {
    return true;
  }
  const tailJoined = tail.join('\n');
  if (BLOCKER_PROMPT_RE.test(tailJoined)) {
    return false;
  }
  return EXPLICIT_RESUME_PROMPT_RE.test(tailJoined) || UNMOUNTED_MCP_RE.test(tailJoined);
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
 * Compute a new-chat URL preserving Google multi-account `/u/<n>/` prefix.
 */
export function buildNewChatUrl(currentUrl) {
  try {
    const parsed = new URL(String(currentUrl || ''));
    const m = parsed.pathname.match(/^\/u\/(\d+)\//);
    if (m) return `https://gemini.google.com/u/${m[1]}/app`;
  } catch {}
  return 'https://gemini.google.com/app';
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
  if (pageState?.delegateManaged) {
    return { resume: false, reason: 'delegate_managed', nextRecord: prev };
  }
  if (pageState?.headlessPhase === 'running') {
    return { resume: false, reason: 'headless_running', nextRecord: prev };
  }
  if (pageState?.needsLogin) {
    return { resume: false, reason: 'needs_login', nextRecord: prev };
  }
  if (pageState?.pageReady === false) {
    return { resume: false, reason: String(pageState.pageNotReadyReason || 'page_not_ready'), nextRecord: prev };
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
  if (pageState?.initialSentinelSuppressed) {
    return { resume: false, reason: 'initial_sentinel_suppressed', nextRecord: prev };
  }
  if (pageState?.sentinelStable === false) {
    return { resume: false, reason: 'sentinel_settling', nextRecord: prev };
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
