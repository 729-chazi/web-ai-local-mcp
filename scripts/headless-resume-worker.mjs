#!/usr/bin/env node
/**
 * Headless Chrome CDP Auto-Resume Worker for web-ai-local-mcp.
 *
 * Reads newline-delimited JSON commands from stdin and writes JSON responses to stdout:
 *   { "id": "...", "cmd": "resume", "url": "https://gemini.google.com/app/...", "account_id": "acct-1" }
 *   { "id": "...", "cmd": "shutdown" }
 *
 * Uses isolated Chrome profiles under ~/.gemini-local-mcp/watcher-profiles/<account_id>,
 * optionally syncing cookies from LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR when configured.
 */

import fs from 'node:fs';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import readline from 'node:readline';
import { createHash } from 'node:crypto';
import { execFileSync, spawn } from 'node:child_process';
import { CdpClient } from './worker/cdp-client.mjs';
import {
  isAxStopVisible,
  openModelPickerViaAxTree,
  verifyModelPickerViaAxTree,
} from './worker/axtree.mjs';

const APP_MENTION_NAME = 'Web AI Local MCP';
const RESUME_SUFFIX = '继续';
const SENTINEL = '[NEED_MCP_RESUME]';
const IDLE_SHUTDOWN_MS = Math.max(
  30 * 1000,
  Number(process.env.MCP_WATCHER_IDLE_EXIT_MS) || 3 * 60 * 1000
);
const _parsedMaxOldSpace = Number.parseInt(process.env.MCP_WATCHER_MAX_OLD_SPACE_MB || '', 10);
// Do not force a low V8 heap cap by default: 384 MB stalls Gemini Web's lazy sidebar history bundle.
const MAX_OLD_SPACE_MB = Number.isFinite(_parsedMaxOldSpace) && _parsedMaxOldSpace > 0
  ? Math.max(512, _parsedMaxOldSpace)
  : 0;
const GEMINI_URL_RE = /^https:\/\/gemini\.google\.com\/(?:u\/\d+\/)?app\/[A-Za-z0-9_-]+(?:[?#].*)?$/;
const GEMINI_HOME_URL_RE = /^https:\/\/gemini\.google\.com\/(?:u\/\d+\/)?app\/?(?:[?#].*)?$/i;
const GEMINI_COMPOSER_SELS = [
  'rich-textarea div.ql-editor[contenteditable="true"]',
  'input-container div.ql-editor[contenteditable="true"]',
  'main div.ql-editor[contenteditable="true"]',
  'rich-textarea [role="textbox"][contenteditable="true"]',
  'input-area-v2 [role="textbox"][contenteditable="true"]',
  'input-container [role="textbox"][contenteditable="true"]',
  'main [role="textbox"][contenteditable="true"]',
];
const FIND_GEMINI_COMPOSER_EXPR = `(() => {
  const isVis = (el) => {
    if (!el || el.isConnected === false) return false;
    const r = el.getBoundingClientRect();
    if (!(r.width > 0 && r.height > 0)) return false;
    if (typeof getComputedStyle === 'function') {
      try {
        const st = getComputedStyle(el);
        if (st && (st.display === 'none' || st.visibility === 'hidden')) return false;
      } catch {}
    }
    return true;
  };
  for (const sel of ${JSON.stringify(GEMINI_COMPOSER_SELS)}) {
    for (const el of document.querySelectorAll(sel)) {
      if (isVis(el)) return el;
    }
  }
  return null;
})()`;
const ACCOUNT_ID_RE = /^[A-Za-z0-9_-]{1,32}$/;

const BLOCKED_MEDIA_URL_PATTERNS = [
  '*.png',
  '*.jpg',
  '*.jpeg',
  '*.webp',
  '*.gif',
  '*.ico',
  '*.woff',
  '*.woff2',
  '*.ttf',
  '*.otf',
  '*.eot',
  '*.mp4',
  '*.webm',
  '*.mp3',
  '*.wav',
  '*.ogg',
];

const CHROME_CANDIDATES = [
  process.env.MCP_HEADLESS_CHROME_BIN || '',
  process.env.MCP_CHROME_PATH || '',
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  '/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary',
  '/Applications/Chromium.app/Contents/MacOS/Chromium',
  '/Applications/Brave Browser.app/Contents/MacOS/Brave Browser',
  '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
].filter(Boolean);

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function isExecutableFile(filePath) {
  if (!filePath) return false;
  try {
    fs.accessSync(filePath, fs.constants.X_OK);
    return fs.statSync(filePath).isFile();
  } catch {
    return false;
  }
}

function findChromeHeadlessShell() {
  const explicit = String(process.env.MCP_HEADLESS_CHROME_BIN || '').trim();
  if (explicit && isExecutableFile(explicit)) return explicit;
  // macOS 上 Google Chrome 登录窗口使用 Chrome Safe Storage 钥匙串加密 Cookies，
  // 而 chrome-headless-shell 使用 Chromium Safe Storage，跨钥匙串无法解密登录态，
  // 因此 macOS 默认继续使用本机 Google Chrome --headless=new + 低内存参数 + 3 分钟空闲退出。
  if (process.platform === 'darwin') return '';

  const home = os.homedir();
  const staticCandidates = [
    path.join(home, '.gemini-local-mcp', 'bin', 'chrome-headless-shell'),
    '/opt/homebrew/bin/chrome-headless-shell',
    '/usr/local/bin/chrome-headless-shell',
  ];
  for (const p of staticCandidates) {
    if (isExecutableFile(p)) return p;
  }

  // 自动发现 Playwright / Puppeteer / Chrome-for-Testing 缓存中的 chrome-headless-shell
  const cacheRoots = [
    path.join(home, 'Library', 'Caches', 'ms-playwright'),
    path.join(home, '.cache', 'ms-playwright'),
    path.join(home, '.cache', 'puppeteer', 'chrome-headless-shell'),
  ];
  for (const root of cacheRoots) {
    try {
      if (!fs.existsSync(root)) continue;
      const dirs = fs.readdirSync(root).sort().reverse();
      for (const dir of dirs) {
        if (!dir.includes('headless_shell') && !dir.includes('mac') && !dir.includes('linux')) continue;
        const base = path.join(root, dir);
        const direct = path.join(base, 'chrome-headless-shell');
        if (isExecutableFile(direct)) return direct;
        try {
          for (const sub of fs.readdirSync(base)) {
            const nested = path.join(base, sub, 'chrome-headless-shell');
            if (isExecutableFile(nested)) return nested;
          }
        } catch {}
      }
    } catch {}
  }
  return '';
}

function findChromeBinary({ preferHeadlessShell = true } = {}) {
  if (preferHeadlessShell) {
    const shellBin = findChromeHeadlessShell();
    if (shellBin) return shellBin;
  }
  for (const p of CHROME_CANDIDATES) {
    if (isExecutableFile(p)) return p;
  }
  throw new Error('未找到本机 Chrome 可执行文件，请设置 MCP_HEADLESS_CHROME_BIN 或 MCP_CHROME_PATH');
}

function isChromeHeadlessShellBinary(binaryPath) {
  const raw = String(binaryPath || '').trim();
  if (!raw) return false;
  let resolved = raw;
  try {
    resolved = fs.realpathSync(raw);
  } catch {}
  return /^chrome-headless-shell(\.exe)?$/i.test(path.basename(resolved));
}

/** 浏览器主版本号（读一次缓存）；读不到返回空串 */
const chromeMajorCache = new Map();
function chromeMajorVersion(binaryPath) {
  if (chromeMajorCache.has(binaryPath)) return chromeMajorCache.get(binaryPath);
  let major = '';
  try {
    const out = execFileSync(binaryPath, ['--version'], { encoding: 'utf8', timeout: 5000 });
    major = (out.match(/(\d+)\.\d+\.\d+/) || [])[1] || '';
  } catch {}
  chromeMajorCache.set(binaryPath, major);
  return major;
}

/** 本机 macOS 版本（客户端提示里的平台版本要和真机一致，免得被当成可疑会话） */
const MAC_PLATFORM_VERSION = (() => {
  try {
    return execFileSync('sw_vers', ['-productVersion'], { encoding: 'utf8', timeout: 3000 }).trim() || '15.0.0';
  } catch {
    return '15.0.0';
  }
})();

/**
 * 无头模式默认 UA 带「HeadlessChrome」，Google 会据此拒绝签发访问令牌
 * （AI Studio 的 GenerateAccessToken 回 401 unauthorized_client，随后 GenerateContent 403「权限遭拒」）。
 * 统一换成普通 Chrome 的 UA 与客户端提示。
 */
function humanUserAgent(binaryPath) {
  const major = chromeMajorVersion(binaryPath) || '140';
  return {
    userAgent: `Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${major}.0.0.0 Safari/537.36`,
    userAgentMetadata: {
      brands: [
        { brand: 'Google Chrome', version: major },
        { brand: 'Chromium', version: major },
        { brand: 'Not)A;Brand', version: '24' },
      ],
      fullVersion: `${major}.0.0.0`,
      platform: 'macOS',
      platformVersion: MAC_PLATFORM_VERSION,
      architecture: process.arch === 'arm64' ? 'arm' : 'x86',
      model: '',
      mobile: false,
    },
  };
}

/** 给当前页面会话套上普通 Chrome 的 UA 与客户端提示（会话断开即失效，每次连页面都要调） */
async function applyHumanUserAgent(cdp) {
  const ua = humanUserAgent(findChromeBinary({ preferHeadlessShell: true }));
  await cdp.send('Network.setUserAgentOverride', { ...ua, acceptLanguage: 'zh-CN,zh;q=0.9,en;q=0.8' }, 5000).catch(() => {});
}

function buildHeadlessLaunchArgs({ binaryPath, port, userDataDir, windowSize = '1366,900' }) {
  const isShell = isChromeHeadlessShellBinary(binaryPath);
  const args = [];
  if (!isShell) {
    args.push('--headless=new');
  }
  const diskCacheMb = Math.max(16, Math.min(1024, Number(process.env.MCP_HEADLESS_DISK_CACHE_MB || 100) || 100));
  const diskCacheBytes = Math.round(diskCacheMb * 1024 * 1024);
  const mediaCacheBytes = 16 * 1024 * 1024;
  args.push(
    `--remote-debugging-port=${port}`,
    `--user-data-dir=${userDataDir}`,
    '--profile-directory=Default',
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-default-apps',
    '--disable-background-networking',
    '--disable-background-timer-throttling',
    '--disable-renderer-backgrounding',
    '--disable-backgrounding-occluded-windows',
    '--disable-sync',
    '--disable-gpu',
    '--disable-extensions',
    '--disable-translate',
    '--metrics-recording-only',
    '--mute-audio',
    '--renderer-process-limit=2',
    `--disk-cache-size=${diskCacheBytes}`,
    `--media-cache-size=${mediaCacheBytes}`,
    ...(MAX_OLD_SPACE_MB > 0 ? [`--js-flags=--max-old-space-size=${MAX_OLD_SPACE_MB}`] : []),
    '--disable-blink-features=AutomationControlled',
    `--user-agent=${humanUserAgent(binaryPath).userAgent}`,
    `--window-size=${windowSize}`,
    'about:blank'
  );
  return args;
}

function pickFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const addr = srv.address();
      const port = typeof addr === 'object' && addr ? addr.port : 0;
      srv.close(() => resolve(port));
    });
  });
}

function resolveExternalProfile(accountId) {
  const safeId = String(accountId || '').trim();
  if (!/^[A-Za-z0-9_-]{1,32}$/.test(safeId)) {
    throw new Error(`非法的账号标识：${safeId}`);
  }
  const extDir = String(process.env.LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR || '').trim();
  if (!extDir) {
    return { profileDir: '', debugPort: 9223 };
  }
  let baseDir;
  if (extDir === '~') {
    baseDir = os.homedir();
  } else if (extDir.startsWith('~/')) {
    baseDir = path.join(os.homedir(), extDir.slice(2));
  } else {
    baseDir = path.resolve(extDir);
  }
  baseDir = path.resolve(baseDir);
  const ensureInsideBase = (candidate) => {
    const resolved = path.resolve(candidate);
    const rel = path.relative(baseDir, resolved);
    if (rel.startsWith('..') || path.isAbsolute(rel)) {
      throw new Error(`账号配置目录越界（必须位于 LOCAL_MCP_EXTERNAL_ACCOUNTS_DIR 内）：${resolved}`);
    }
    return resolved;
  };
  const accountsFile = path.join(baseDir, 'accounts.json');
  let debugPort = 9223;
  try {
    if (fs.existsSync(accountsFile)) {
      const data = JSON.parse(fs.readFileSync(accountsFile, 'utf8'));
      if (typeof data.debugPort === 'number' && data.debugPort > 0) debugPort = data.debugPort;
      for (const acct of data.accounts || []) {
        if (acct && acct.id === safeId && acct.profileDir) {
          return { profileDir: ensureInsideBase(acct.profileDir), debugPort };
        }
      }
    }
  } catch {}
  return {
    profileDir: ensureInsideBase(path.join(baseDir, 'profiles', safeId)),
    debugPort,
  };
}

function getWatcherProfileDir(accountId) {
  const base = path.join(os.homedir(), '.gemini-local-mcp', 'watcher-profiles');
  fs.mkdirSync(base, { recursive: true, mode: 0o700 });
  const dir = path.join(base, accountId);
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  return dir;
}

function killProcessGroup(proc, forceImmediate = false) {
  if (!proc || proc.exitCode !== null) return;
  if (forceImmediate) {
    try {
      process.kill(-proc.pid, 'SIGKILL');
    } catch {
      try {
        proc.kill('SIGKILL');
      } catch {}
    }
    return;
  }
  try {
    process.kill(-proc.pid, 'SIGTERM');
  } catch {
    try {
      proc.kill('SIGTERM');
    } catch {}
  }
  setTimeout(() => {
    if (proc.exitCode === null) {
      try {
        process.kill(-proc.pid, 'SIGKILL');
      } catch {
        try {
          proc.kill('SIGKILL');
        } catch {}
      }
    }
  }, 2000).unref();
}

/**
 * 先让 Chrome 自己正常退出（Browser.close 后等它把登录 Cookie 写回磁盘、自己退掉），等不到才强杀整组进程。
 * 直接对整组发 SIGTERM 会把网络进程和浏览器一起打断：配置目录被记成「意外退出」，下次打开会问要不要恢复页面，
 * 刚轮换的登录 Cookie 也可能没写盘。
 */
const procAlive = (proc) => Boolean(proc) && proc.exitCode === null && proc.signalCode === null;

async function closeChromeGracefully(proc, port, waitMs = 5000, killWaitMs = 1800) {
  if (!procAlive(proc)) return;
  if (port) {
    // 整个「请 Chrome 自己退出」的过程共用一个时限（发命令 + 等退出），免得这一步拖过上层的等待时限
    const deadline = Date.now() + waitMs;
    const left = (cap) => Math.max(100, Math.min(cap, deadline - Date.now()));
    let cdp = null;
    let closeSent = false;
    try {
      const version = await fetchJson(`http://127.0.0.1:${port}/json/version`, left(800));
      if (version?.webSocketDebuggerUrl) {
        cdp = new CdpClient(version.webSocketDebuggerUrl);
        await cdp.connect(left(800));
        closeSent = true;
        await cdp.send('Browser.close', {}, left(800)).catch(() => {});
      }
    } catch {
    } finally {
      try {
        cdp?.close();
      } catch {}
    }
    if (closeSent) while (procAlive(proc) && Date.now() < deadline) await sleep(100);
  }
  await killProcessGroupAndWait(proc, killWaitMs);
}

async function killProcessGroupAndWait(proc, waitMs = 1800) {
  if (!procAlive(proc)) return;
  try {
    process.kill(-proc.pid, 'SIGTERM');
  } catch {
    try {
      proc.kill('SIGTERM');
    } catch {}
  }
  const deadline = Date.now() + waitMs;
  while (procAlive(proc) && Date.now() < deadline) {
    await sleep(100);
  }
  if (procAlive(proc)) {
    killProcessGroup(proc, true);
    await sleep(100);
  }
}

async function fetchJson(url, timeoutMs = 4000, method = 'GET') {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(url, { method, signal: ctrl.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } finally {
    clearTimeout(timer);
  }
}

async function createIsolatedPageTarget(port, timeoutMs = 6000) {
  const endpoint = `http://127.0.0.1:${port}/json/new?about%3Ablank`;
  for (const method of ['PUT', 'GET']) {
    try {
      const target = await fetchJson(endpoint, timeoutMs, method);
      if (target && target.id && target.webSocketDebuggerUrl) return target;
    } catch {}
  }
  return null;
}

async function closeIsolatedPageTarget(port, targetId, timeoutMs = 3000) {
  if (!port || !targetId) return;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    await fetch(`http://127.0.0.1:${port}/json/close/${encodeURIComponent(targetId)}`, { signal: ctrl.signal });
  } catch {
    // ignore close errors when Chrome/tab is already gone
  } finally {
    clearTimeout(timer);
  }
}

async function waitForTarget(port, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const list = await fetchJson(`http://127.0.0.1:${port}/json/list`, 2000);
      const page = list.find((t) => t.type === 'page' && t.webSocketDebuggerUrl && !isTargetOwnedByDelegate(t.id));
      if (page) return page;
      if (list.some((t) => t.type === 'page')) {
        const fresh = await createIsolatedPageTarget(port, 3000);
        if (fresh) return fresh;
      }
    } catch {}
    await sleep(250);
  }
  throw new Error(`CDP 端口 ${port} 超时未就绪`);
}

// 读资料夹锁：没锁返回 null；锁格式怪或在别的机器上返回 { pid: 0 }（当成被占用，但不认领）
function readProfileLock(profileDir) {
  let str = '';
  try {
    str = String(fs.readlinkSync(path.join(profileDir, 'SingletonLock')));
  } catch {
    return null;
  }
  const idx = str.lastIndexOf('-');
  if (idx <= 0) return { pid: 0 };
  const lockHost = str.slice(0, idx);
  const pidStr = str.slice(idx + 1);
  if (!/^\d+$/.test(pidStr)) return { pid: 0 };
  const localHost = os.hostname();
  if (localHost && lockHost && lockHost !== localHost) return { pid: 0 };
  const pid = Number(pidStr);
  return { pid: Number.isInteger(pid) && pid > 0 ? pid : 0 };
}

function isProfileLockedByLiveProcess(profileDir) {
  const lock = readProfileLock(profileDir);
  if (!lock) return false;
  if (!lock.pid) return true;
  const pid = lock.pid;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    // EPERM means the process exists (owned by another user); ESRCH means stale symlink
    return err && err.code === 'EPERM';
  }
}

// 上一个工作进程被强杀时留下的无头 Chrome 会一直占着资料夹，这个号就被误报成「正在登录」。
// 只认无头、父进程已是 1（没人管）、且用的正是这个资料夹的 Chrome；用户开的可见登录窗口不碰。
async function killOrphanHeadlessOnProfile(profileDir) {
  const pid = readProfileLock(profileDir)?.pid || 0;
  if (!pid) return false;
  let info = '';
  try {
    info = execFileSync('ps', ['-o', 'ppid=,command=', '-p', String(pid)], { encoding: 'utf8', timeout: 3000 }).trim();
  } catch {
    return false;
  }
  const m = info.match(/^(\d+)\s+(.*)$/s);
  if (!m) return false;
  const ppid = Number(m[1]);
  const cmd = m[2];
  const ownedByPool =
    Array.from(browserPool.values()).some((e) => e.proc && e.proc.pid === pid) ||
    Array.from(liveChromes).some((p) => p.pid === pid);
  // chrome-headless-shell 不带 --headless 参数，按程序名认
  const headless = /(?:^|\s)--headless(?:=|\s|$)/.test(cmd) || /chrome-headless-shell/i.test(cmd);
  const dirArg = `--user-data-dir=${profileDir}`;
  const at = cmd.indexOf(dirArg);
  const exactDir = at >= 0 && /^(\s|$)/.test(cmd.slice(at + dirArg.length, at + dirArg.length + 1));
  if (ownedByPool || ppid !== 1 || !headless || !exactDir) return false;
  try {
    process.kill(-pid, 'SIGTERM');
  } catch {
    try {
      process.kill(pid, 'SIGTERM');
    } catch {}
  }
  for (let i = 0; i < 30 && isProfileLockedByLiveProcess(profileDir); i += 1) await sleep(100);
  if (isProfileLockedByLiveProcess(profileDir)) {
    try {
      process.kill(-pid, 'SIGKILL');
    } catch {
      try {
        process.kill(pid, 'SIGKILL');
      } catch {}
    }
    await sleep(300);
  }
  return !isProfileLockedByLiveProcess(profileDir);
}

async function extractGoogleCookiesFromProfile(accountId) {
  const { profileDir } = resolveExternalProfile(accountId);
  if (!profileDir || !fs.existsSync(profileDir)) {
    throw new Error(`账号 ${accountId} 无头浏览器尚未登录，请在 /activity 设置面板点击「登录账号」完成一次登录`);
  }
  // 严格保护外部工具正在使用的原 profile，避免注入多余标签页或争抢 SingletonLock
  if (isProfileLockedByLiveProcess(profileDir)) {
    throw new Error(`账号 ${accountId} 的浏览器配置目录正在被其他进程占用，请稍后再试`);
  }
  const chromeBin = findChromeBinary({ preferHeadlessShell: true });
  const freePort = await pickFreePort();
  if (exiting) throw new Error('无头浏览器工作进程正在退出');
  let proc = null;
  try {
    proc = spawn(
      chromeBin,
      buildHeadlessLaunchArgs({
        binaryPath: chromeBin,
        port: freePort,
        userDataDir: profileDir,
        windowSize: '1280,900',
      }),
      { stdio: 'ignore', detached: true }
    );
    const spawned = proc;
    liveChromes.add(spawned);
    spawned.on('exit', () => liveChromes.delete(spawned));
    spawned.on('error', () => liveChromes.delete(spawned));
    const target = await waitForTarget(freePort, 12000);
    const cdp = new CdpClient(target.webSocketDebuggerUrl);
    await cdp.connect();
    try {
      await applyHumanUserAgent(cdp);
      await cdp.send('Network.enable');
      await sleep(800);
      const { cookies } = await cdp.send('Network.getAllCookies');
      const googleCookies = (cookies || []).filter((c) => {
        const d = String(c.domain || '').toLowerCase();
        return d.endsWith('google.com') || d === 'google.com';
      });
      if (!googleCookies.some((c) => c.name === '__Secure-1PSID' && c.value)) {
        throw new Error(`账号 ${accountId} 未登录或登录已过期，请在设置面板点击「登录无头账号」完成登录`);
      }
      // 关浏览器交给 finally 里的 closeChromeGracefully：它发 Browser.close 后会等 Chrome 自己退出
      return googleCookies;
    } finally {
      cdp.close();
    }
  } finally {
    await closeChromeGracefully(proc, freePort);
  }
}

/**
 * 要不要从外部工具的浏览器配置目录拷登录 Cookie 过来。默认不拷：
 * 拷过来后同一个 Google 登录会话同时活在两个浏览器里，常用的一边一直在轮换 __Secure-1PSIDTS，
 * 少用的一边停在旧值上换不动，过一两天可能被 Google 判成「已退出账号」。
 * 各自登录各自的；确需拷贝时设 MCP_SYNC_EXTERNAL_COOKIES=1。
 */
function syncExternalCookiesEnabled() {
  return envSwitch('MCP_SYNC_EXTERNAL_COOKIES', false);
}

// Per-account warm headless Chrome pool
const browserPool = new Map(); // accountId -> { proc, port, lastUsedAt, cookiesSynced }
// 留着可以追问的 AI Studio 对话页：sessionId -> { cdp, accountId, inspectExpr, ... }，空闲超过 SESSION_IDLE_MS 自动关
const aistudioSessions = new Map();
// 活跃中的 gemini-web 委派专属常驻标签页：taskId -> { cdp, targetId, accountId, chatUrl, convId, port, createdAt, lastUsedAt }
// 派发后保留原标签页实时流，避免切走 about:blank 导致后续 MCP 权限弹窗（如 report_task_done）无法渲染。
const delegateTabs = new Map();
const DELEGATE_TAB_IDLE_MS = 20 * 60 * 1000;
const MAX_DELEGATE_TABS_PER_ACCOUNT = 3;

function isTargetOwnedByDelegate(targetId) {
  if (!targetId) return false;
  for (const tab of delegateTabs.values()) {
    if (tab.targetId === targetId) return true;
  }
  return false;
}

/**
 * 关掉一个号的常驻无头浏览器，下次用时重开。这个号上还留着追问的对话或活跃委派页时不动，返回 false 让调用方直接换号。
 */
async function restartAccountBrowser(accountId) {
  for (const sess of aistudioSessions.values()) {
    if (sess.accountId === accountId) return false;
  }
  for (const tab of delegateTabs.values()) {
    if (tab.accountId === accountId) return false;
  }
  const stale = browserPool.get(accountId);
  if (!stale) return true;
  browserPool.delete(accountId);
  await closeChromeGracefully(stale.proc, stale.port);
  return true;
}
// 本进程拉起、还活着的每一个无头 Chrome（含还没进 browserPool 的）：退出时逐个关掉，不留没人管的 Chrome
const liveChromes = new Set();

async function ensureWatcherBrowser(accountId, forceSyncCookies = false) {
  let entry = browserPool.get(accountId);
  if (entry && entry.proc && entry.proc.exitCode === null) {
    try {
      await fetchJson(`http://127.0.0.1:${entry.port}/json/version`, 2000);
      entry.lastUsedAt = Date.now();
      if (forceSyncCookies && syncExternalCookiesEnabled()) {
        await injectCookiesIntoBrowser(entry.port, accountId);
        entry.cookiesSynced = true;
      }
      return entry;
    } catch {
      await killProcessGroupAndWait(entry.proc, 1200);
      browserPool.delete(accountId);
    }
  }

  if (exiting) throw new Error('无头浏览器工作进程正在退出');
  const chromeBin = findChromeBinary({ preferHeadlessShell: true });
  const watcherDir = getWatcherProfileDir(accountId);
  if (isProfileLockedByLiveProcess(watcherDir)) await killOrphanHeadlessOnProfile(watcherDir);
  if (isProfileLockedByLiveProcess(watcherDir)) {
    const lockErr = new Error(`账号 ${accountId} 正在进行登录或被其他 Chrome 窗口占用，请完成登录后关闭该窗口`);
    lockErr.code = 'LOGIN_IN_PROGRESS';
    throw lockErr;
  }
  const hasExistingCookies = fs.existsSync(path.join(watcherDir, 'Default', 'Cookies'));
  const port = await pickFreePort();
  if (exiting) throw new Error('无头浏览器工作进程正在退出');
  const proc = spawn(
    chromeBin,
    buildHeadlessLaunchArgs({
      binaryPath: chromeBin,
      port,
      userDataDir: watcherDir,
      windowSize: '1366,900',
    }),
    { stdio: 'ignore', detached: true }
  );
  liveChromes.add(proc);
  proc.on('exit', () => liveChromes.delete(proc));
  proc.on('error', () => liveChromes.delete(proc));
  try {
    await waitForTarget(port, 15000);
    entry = { proc, port, lastUsedAt: Date.now(), cookiesSynced: hasExistingCookies };
    browserPool.set(accountId, entry);

    // 仅在首次初始化（尚无本地 Cookies DB）或强制重同步时从外部账号目录复制 Cookie，
    // 避免覆盖用户直接在 watcher-profiles 中登录的原生 DBSC 持久会话。
    if ((forceSyncCookies || !hasExistingCookies) && syncExternalCookiesEnabled()) {
      try {
        await injectCookiesIntoBrowser(port, accountId);
        entry.cookiesSynced = true;
      } catch (syncErr) {
        if (forceSyncCookies) throw syncErr;
      }
    }
    return entry;
  } catch (err) {
    browserPool.delete(accountId);
    await killProcessGroupAndWait(proc, 1500);
    throw err;
  }
}

async function injectCookiesIntoBrowser(port, accountId) {
  const cookies = await extractGoogleCookiesFromProfile(accountId);
  const nowSec = Date.now() / 1000;
  const hasAuthCookie =
    Array.isArray(cookies) &&
    cookies.some((c) => {
      const name = String(c?.name || '');
      const value = String(c?.value || '').trim();
      const domain = String(c?.domain || '').toLowerCase();
      const expires = Number(c?.expires ?? -1);
      const isAuthName = name === 'SID' || name === '__Secure-1PSID' || name === '__Secure-3PSID';
      const isGoogleDomain = domain === 'google.com' || domain.endsWith('.google.com');
      const notExpired = !(Number.isFinite(expires) && expires > 0 && expires <= nowSec);
      return isAuthName && value.length > 0 && isGoogleDomain && notExpired;
    });
  if (!hasAuthCookie) {
    throw new Error(`账号 ${accountId} 源配置中未找到有效的 Google 登录态 Cookie，已保留现有配置不做清空`);
  }
  const target = await waitForTarget(port, 8000);
  const cdp = new CdpClient(target.webSocketDebuggerUrl);
  await cdp.connect();
  try {
    await applyHumanUserAgent(cdp);
    await cdp.send('Network.enable');
    await cdp.send('Network.clearBrowserCookies').catch(() => {});
    for (const c of cookies) {
      try {
        const isHostCookie = String(c.name || '').startsWith('__Host-') || !String(c.domain || '').startsWith('.');
        const cleanHost = String(c.domain || '').replace(/^\./, '');
        const param = {
          name: c.name,
          value: c.value,
          path: c.path || '/',
          secure: !!c.secure,
          httpOnly: !!c.httpOnly,
        };
        if (isHostCookie && cleanHost) {
          param.url = `https://${cleanHost}${param.path}`;
        } else {
          param.domain = c.domain;
        }
        if (c.sameSite) param.sameSite = c.sameSite;
        if (typeof c.expires === 'number' && c.expires > 0) param.expires = c.expires;
        await cdp.send('Network.setCookie', param, 5000);
      } catch {}
    }
  } finally {
    cdp.close();
  }
}

function buildInspectPageExpr(expectedConvId = '', expectedUserSuffix = '') {
  return `(() => {
  const href = String(location.href || '');
  const pathname = String(location.pathname || '');
  const expectedId = ${JSON.stringify(String(expectedConvId || ''))};
  const convMatch = pathname.match(/^\\/(?:u\\/\\d+\\/)?app\\/([A-Za-z0-9_-]+)(?:\\/|$)/);
  const geminiOrigin = location.origin === "https://gemini.google.com";
  const onTargetConv = geminiOrigin && (!expectedId || Boolean(convMatch && convMatch[1] === expectedId));
  const onBareAppHome = geminiOrigin && /^\\/(?:u\\/\\d+\\/)?app\\/?$/.test(pathname);
  const isVisibleEl = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const hasSignedInAvatar = Boolean(
    document.querySelector('a[href*="accounts.google.com/SignOutOptions"], a[href*="accounts.google.com"][aria-label*="@"], a[aria-label*="Google"][aria-label*="@"]')
  );
  const hasServiceLoginLink = Boolean(
    document.querySelector('a[href*="accounts.google.com/ServiceLogin"], a[href*="accounts.google.com/v3/signin"]')
  );
  const loginButtonSelectors = [
    'button[aria-label="Sign in" i]',
    'a[aria-label="Sign in" i]',
    'button[aria-label="登录"]',
    'a[aria-label="登录"]',
  ];
  let hasSignInUi = !hasSignedInAvatar && hasServiceLoginLink;
  if (!hasSignInUi && !hasSignedInAvatar) {
    for (const sel of loginButtonSelectors) {
      for (const n of document.querySelectorAll(sel)) {
        if (isVisibleEl(n)) { hasSignInUi = true; break; }
      }
      if (hasSignInUi) break;
    }
  }
  const isLogin = href.includes('accounts.google.com') || hasSignInUi;
  const stopSelectors = [
    'button[aria-label*="Stop" i]',
    'button[aria-label*="停止"]',
    'button[mattooltip*="Stop" i]',
    'button[mattooltip*="停止"]',
    '.stop-icon',
  ];
  let generating = false;
  for (const sel of stopSelectors) {
    for (const n of document.querySelectorAll(sel)) {
      if (isVisibleEl(n)) { generating = true; break; }
    }
    if (generating) break;
  }
  const respSelectors = ['model-response', '[data-message-author-role="model"]', '.response-container', '.model-response-text'];
  let latestText = '';
  let respCount = 0;
  for (const sel of respSelectors) {
    const list = Array.from(document.querySelectorAll(sel));
    if (list.length > 0) {
      respCount = list.length;
      const last = list[list.length - 1];
      latestText = (last.innerText || last.textContent || '').trim();
      break;
    }
  }
  // Observe only turn count and whether the last user turn matches the
  // proposed continuation. No user message text leaves this expression.
  let userTurnCount = 0;
  let userTurnMatches = false;
  const expectedSuffix = ${JSON.stringify(String(expectedUserSuffix || ''))};
  const cleanTurn = value => String(value || '').replace(/\\s+/g,' ').trim();
  for (const sel of ['user-query','[data-message-author-role="user"]','.user-query-container']) {
    const turns = Array.from(document.querySelectorAll(sel));
    if (!turns.length) continue;
    userTurnCount = turns.length;
    const last = turns[turns.length - 1];
    const content = last.querySelector('query-text, .query-text, [data-test-id="user-query-content"]') || last;
    const actual = cleanTurn(content.innerText || content.textContent || '');
    const fullActual = cleanTurn(last.innerText || last.textContent || '');
    const suffix = cleanTurn(expectedSuffix);
    const mention = ${JSON.stringify(APP_MENTION_NAME)};
    const mentionLower = mention.toLowerCase();
    const suffixLower = suffix.toLowerCase();
    const actualLower = actual.toLowerCase();
    const fullLower = fullActual.toLowerCase();
    const maxLen = mention.length + suffix.length + 32;
    userTurnMatches = Boolean(suffix) && (
      actual === suffix
      || actual === mention + ' ' + suffix
      || actual === '@' + mention + ' ' + suffix
      || actual === suffix + ' ' + mention
      || actual === suffix + ' @' + mention
      || (actualLower.includes(suffixLower) && actualLower.includes(mentionLower) && actual.length <= maxLen)
      || (fullLower.includes(suffixLower) && fullLower.includes(mentionLower) && fullActual.length <= maxLen)
    );
    break;
  }
  const composerEl = ${FIND_GEMINI_COMPOSER_EXPR};
  const composerFound = Boolean(composerEl);
  const composerText = composerEl ? (composerEl.innerText || composerEl.textContent || '').trim() : '';
  const lines = latestText.split(/\\r?\\n/).map(s => s.trim()).filter(Boolean);
  const tailLines = lines.slice(-5);
  const stripDecor = (l) => l.replace(/^[\\s>*_\`~•\\-]+|[\\s*_\`~。！!.]+$/g, '').trim();
  const hasExactSentinel = tailLines.some(l => stripDecor(l) === ${JSON.stringify(SENTINEL)});
  const tailBlock = tailLines.join(' ').slice(-420);
  const blockerRe = /(?:请先登录|请提供|请告诉我|需要你手动|请手动|请确认后再|请先在设置面板)/;
  const explicitRe = /(?:请|麻烦|直接|回复|发送|输入|等待|切回|未挂载|没有挂载|无法调用)[^。！？!?]{0,40}(?:(?:继续|续接|重新挂载|唤醒)[^。！？!?]{0,24}@?Web AI Local MCP|@?Web AI Local MCP[^。！？!?]{0,24}(?:继续|续接|重新挂载|唤醒))/i;
  const unmountedRe = /(?:未挂载|没有挂载|无法调用|需要重新挂载|自动唤醒回合)[^。！？!?]{0,30}(?:本地工具|本地\\s*MCP|Web AI Local MCP)/i;
  const hasSentinel = hasExactSentinel || (!blockerRe.test(tailBlock) && (explicitRe.test(tailBlock) || unmountedRe.test(tailBlock)));
  const fingerprint = respCount > 0 ? (String(respCount) + ':' + tailLines.join('|').slice(-200)) : '';
  return {
    href,
    pathname,
    onTargetConv,
    onBareAppHome,
    isLogin,
    generating,
    respCount,
    latestTextLen: latestText.length,
    userTurnCount,
    userTurnMatches,
    composerFound,
    composerText,
    hasSentinel,
    fingerprint,
  };
})()`;
}

async function ensureLockedModelInHeadless(cdp, lockModel = undefined) {
  const hasExplicit = lockModel !== undefined && lockModel !== null;
  const rawTarget = String(hasExplicit ? lockModel : (process.env.MCP_HEADLESS_LOCK_MODEL || '')).trim();
  if (!rawTarget || /^(?:off|none|0|false)$/i.test(rawTarget)) {
    return { ok: true, status: 'disabled', target: '' };
  }
  const target = rawTarget.slice(0, 32);

  const parseModelTarget = (raw) => {
    const clean = String(raw || '').replace(/\s+/g, ' ').trim();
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
  };
  const initialParsed = parseModelTarget(target);

  // Detect Gemini Web Chat vs Task mode segmented buttons before locking model.
  // In Task mode, Gemini Web hides the thinking_level submenu, so downgrade to baseModel (e.g. "Pro").
  const pageMode = await cdp
    .evalJs(`(() => {
      const taskRe = /^(?:任务|任務|tasks?|task\\s*mode|任务模式|任務模式)$/i;
      const chatRe = /^(?:对话|對話|聊天|chat|chat\\s*mode|对话模式|對話模式)$/i;
      const isVis = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      };
      const cleanTxt = (el) => {
        if (!el) return '';
        try {
          const clone = el.cloneNode(true);
          clone.querySelectorAll('mat-icon, svg, [aria-hidden="true"]').forEach((n) => n.remove());
          const t = (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
          if (t) return t;
        } catch {}
        return (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
      };
      const isSelected = (el) =>
        el.getAttribute('aria-pressed') === 'true' ||
        el.getAttribute('aria-selected') === 'true' ||
        el.getAttribute('aria-checked') === 'true';
      const scopeRoots = Array.from(document.querySelectorAll('input-area-v2, input-container, chat-window, main'));
      const roots = scopeRoots.length > 0 ? scopeRoots : [document.body || document.documentElement];
      const sel = 'button.gem-segmented-button-action, button[aria-pressed], button[aria-selected], [role="tab"], [role="radio"]';
      const seen = new Set();
      let foundChatSelected = false;
      let foundTaskSelected = false;
      let foundPaired = false;
      for (const root of roots) {
        if (!root) continue;
        for (const el of root.querySelectorAll(sel)) {
          if (!el || seen.has(el) || !isVis(el)) continue;
          seen.add(el);
          if (el.closest('conversations-list, mat-sidenav, nav, aside, model-response, user-query, mat-dialog-container, [role="dialog"]')) continue;
          const txt = cleanTxt(el);
          const aria = String(el.getAttribute('aria-label') || '').trim();
          const isTask = taskRe.test(txt) || taskRe.test(aria);
          const isChat = chatRe.test(txt) || chatRe.test(aria);
          if (!isTask && !isChat) continue;
          const parent = el.parentElement;
          const group = (parent && parent.closest && parent.closest('chat-spark-toggle, gem-segmented-button-row, [role="group"], [role="tablist"], [role="radiogroup"], fieldset, input-area-v2, input-container')) || parent;
          const sibs = group ? Array.from(group.querySelectorAll(sel)) : [];
          const hasPair = sibs.some((s) => {
            if (!s || s === el || !isVis(s)) return false;
            const st = cleanTxt(s);
            const sa = String(s.getAttribute('aria-label') || '').trim();
            return isTask ? (chatRe.test(st) || chatRe.test(sa)) : (taskRe.test(st) || taskRe.test(sa));
          });
          if (!hasPair) continue;
          foundPaired = true;
          if (isTask && isSelected(el)) foundTaskSelected = true;
          if (isChat && isSelected(el)) foundChatSelected = true;
        }
      }
      if (foundPaired) {
        if (foundTaskSelected && !foundChatSelected) return 'task';
        if (foundChatSelected && !foundTaskSelected) return 'chat';
      }
      return 'unknown';
    })()`)
    .catch(() => 'unknown');

  const effectiveTarget =
    pageMode === 'task' && initialParsed.thinkingLevel ? initialParsed.baseModel : target;
  const parsedTarget = parseModelTarget(effectiveTarget);

  const sharedHelpersSource = `
    const parsedTarget = ${JSON.stringify(parsedTarget)};
    const matchesSingle = (txt, needle) => {
      const clean = String(txt || '').replace(/\\s+/g, ' ').trim();
      const t = String(needle || '').replace(/\\s+/g, ' ').trim();
      if (!clean || !t) return false;
      if (/^[a-z0-9._+-]+$/i.test(t)) {
        const esc = t.replace(/[.*+?^\${}()|[\\]\\\\]/g, '\\\\$&');
        return new RegExp('(?:^|[^a-z0-9])' + esc + '(?:$|[^a-z0-9])', 'i').test(clean);
      }
      if (/^[\\u4e00-\\u9fff]+$/.test(t)) {
        const esc = t.replace(/[.*+?^\${}()|[\\]\\\\]/g, '\\\\$&');
        return new RegExp('(?:^|[^a-z0-9\\\\u4e00-\\\\u9fff])' + esc + '(?:$|[^a-z0-9\\\\u4e00-\\\\u9fff])').test(clean);
      }
      return clean.toLowerCase().includes(t.toLowerCase());
    };
    const matchesPickerLabel = (txt) => {
      if (!parsedTarget.thinkingLevel) return matchesSingle(txt, parsedTarget.full);
      if (!matchesSingle(txt, parsedTarget.baseModel)) return false;
      if (parsedTarget.thinkingLevel === '高' || parsedTarget.thinkingLevel === '中') {
        return parsedTarget.levelAliases.some((al) => matchesSingle(txt, al));
      }
      return !['高', 'high', '中', 'medium'].some((al) => matchesSingle(txt, al));
    };
  `;

  const checkAndOpenExpr = `(() => {
    ${sharedHelpersSource}
    const knownRe = /(?:^|[^a-z0-9])(?:fast|thinking|pro|flash|ultra|gemini|2\\.5|3\\.0|3\\.1|4\\.0)(?:$|[^a-z0-9])|(?:快速|思考|推理|模型)/i;
    const forbiddenRe = /(?:send|stop|upload|attach|settings|sign\\s*out|delete|share|new\\s*chat|rename|pin|help|feedback|upgrade|subscribe|account|profile|conversation|more\\s*options|发送|停止|上传|附件|设置|退出|删除|分享|新对话|重命名|帮助|反馈|升级|订阅|账号|账户|更多|选项)/i;
    const isVis = (el) => {
      if (!el) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
    };
    const cleanBtnText = (el) => {
      if (!el) return '';
      try {
        const clone = el.cloneNode(true);
        clone.querySelectorAll('mat-icon, svg, [aria-hidden="true"]').forEach((n) => n.remove());
        const txt = (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
        if (txt) return txt;
      } catch {}
      return (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
    };
    const unwrapPicker = (el) => {
      if (!el) return null;
      if ((el.tagName || '').toUpperCase() === 'BUTTON') return el;
      const inner = el.querySelector && el.querySelector('button');
      if (inner) return isVis(inner) ? inner : null;
      return el;
    };
    const findPicker = () => {
      const explicitSels = [
        '[data-test-id="bard-mode-menu-button"]',
        'bard-mode-switcher button',
        '[data-test-id*="model-picker" i] button',
        '[data-test-id*="mode-switcher" i] button',
        'button.input-area-switch',
      ];
      for (const sel of explicitSels) {
        for (const btn of document.querySelectorAll(sel)) {
          if (!isVis(btn)) continue;
          if (btn.closest('model-response, user-query, nav, aside, mat-dialog-container, [role="dialog"]')) continue;
          const resolved = unwrapPicker(btn);
          if (resolved) return resolved;
        }
      }
      const fallbackSels = [
        'input-container button',
        'input-area-v2 button',
        'header button',
        'top-bar-actions button',
        'main button[aria-haspopup]',
        'main button[aria-expanded]',
      ];
      for (const sel of fallbackSels) {
        for (const btn of document.querySelectorAll(sel)) {
          if (!isVis(btn)) continue;
          if (
            btn.closest(
              'model-response, user-query, nav, aside, mat-dialog-container, [role="dialog"], ' +
                '[data-test-id*="conversation" i], [data-test-id*="chat-title" i], [data-test-id*="account" i]'
            )
          ) {
            continue;
          }
          if (!btn.hasAttribute('aria-haspopup') && !btn.hasAttribute('aria-expanded')) continue;
          const combined = (cleanBtnText(btn) + ' ' + (btn.getAttribute('aria-label') || '')).trim();
          if (!combined || combined.length > 64) continue;
          if (forbiddenRe.test(combined)) continue;
          if (knownRe.test(combined) || (parsedTarget.baseModel && matchesSingle(combined, parsedTarget.baseModel))) return btn;
        }
      }
      return null;
    };
    const picker = findPicker();
    if (!picker) return { status: 'no_picker' };
    const label = (cleanBtnText(picker) + ' ' + (picker.getAttribute('aria-label') || '')).trim();
    if (matchesPickerLabel(label)) return { status: 'already_locked', label };
    picker.click();
    return { status: 'opened', label };
  })()`;

  const matchesSingleHost = (txt, needle) => {
    const clean = String(txt || '').replace(/\s+/g, ' ').trim();
    const t = String(needle || '').replace(/\s+/g, ' ').trim();
    if (!clean || !t) return false;
    if (/^[a-z0-9._+-]+$/i.test(t)) {
      const esc = t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      return new RegExp('(?:^|[^a-z0-9])' + esc + '(?:$|[^a-z0-9])', 'i').test(clean);
    }
    if (/^[\u4e00-\u9fff]+$/.test(t)) {
      const esc = t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      return new RegExp('(?:^|[^a-z0-9\\u4e00-\\u9fff])' + esc + '(?:$|[^a-z0-9\\u4e00-\\u9fff])').test(clean);
    }
    return clean.toLowerCase().includes(t.toLowerCase());
  };
  const matchesPickerLabelHost = (txt) => {
    if (!parsedTarget.thinkingLevel) return matchesSingleHost(txt, parsedTarget.full);
    if (!matchesSingleHost(txt, parsedTarget.baseModel)) return false;
    if (parsedTarget.thinkingLevel === '高' || parsedTarget.thinkingLevel === '中') {
      return parsedTarget.levelAliases.some((al) => matchesSingleHost(txt, al));
    }
    return !['高', 'high', '中', 'medium'].some((al) => matchesSingleHost(txt, al));
  };

  let openRes = await cdp.evalJs(checkAndOpenExpr).catch(() => ({ status: 'eval_error' }));
  if (!openRes || openRes.status === 'no_picker') {
    const axOpen = await openModelPickerViaAxTree(cdp, {
      targetBaseModel: parsedTarget.baseModel,
      matchesLabelFn: matchesPickerLabelHost,
    }).catch(() => null);
    if (axOpen && axOpen.status && axOpen.status !== 'no_picker') {
      openRes = axOpen;
    }
  }
  if (!openRes || openRes.status !== 'opened') {
    const st =
      openRes?.status === 'already_locked' && effectiveTarget !== target
        ? 'task_mode_base_locked'
        : openRes?.status || 'no_picker';
    return { ok: openRes?.status === 'already_locked', status: st, target: effectiveTarget };
  }

  const buildPickOptionExpr = (needleList) => `(() => {
    const needles = ${JSON.stringify(needleList)};
    const cleanNeedles = needles.map((n) => String(n || '').replace(/\\s+/g, ' ').trim()).filter(Boolean);
    const upgradeRe = /(?:upgrade|subscribe|升级|订阅)/i;
    const descFirstLineRe = /(?:^|[^a-z0-9])(?:fast|thinking|pro|flash|ultra|2\\.5|3\\.0|3\\.1|4\\.0)(?:$|[^a-z0-9])|(?:快速|思考|推理)/i;
    const iconClassRe = /(?:^|\\s)(?:mat-icon|material-icons|material-symbols|google-symbols|google-material-icons)/;
    const blockTags = new Set(['DIV', 'P', 'LI', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'SECTION', 'ARTICLE', 'HEADER', 'FOOTER']);
    const matchesNeedle = (txt, t) => {
      const clean = String(txt || '').replace(/\\s+/g, ' ').trim();
      if (!clean || !t) return false;
      if (/^[a-z0-9._+-]+$/i.test(t)) {
        const esc = t.replace(/[.*+?^\${}()|[\\]\\\\]/g, '\\\\$&');
        return new RegExp('(?:^|[^a-z0-9])' + esc + '(?:$|[^a-z0-9])', 'i').test(clean);
      }
      if (/^[\\u4e00-\\u9fff]+$/.test(t)) {
        const esc = t.replace(/[.*+?^\${}()|[\\]\\\\]/g, '\\\\$&');
        return new RegExp('(?:^|[^a-z0-9\\\\u4e00-\\\\u9fff])' + esc + '(?:$|[^a-z0-9\\\\u4e00-\\\\u9fff])').test(clean);
      }
      return clean.toLowerCase().includes(t.toLowerCase());
    };
    const matchesAny = (txt) => cleanNeedles.some((n) => matchesNeedle(txt, n));
    const exactAny = (txt) => {
      const lo = String(txt || '').replace(/\\s+/g, ' ').trim().toLowerCase();
      return Boolean(lo) && cleanNeedles.some((n) => lo === n.toLowerCase());
    };
    const getLines = (root) => {
      if (!root) return [];
      const chunks = [];
      const walk = (node) => {
        if (!node) return;
        if (node.nodeType === 3) {
          chunks.push(node.nodeValue || '');
          return;
        }
        if (node.nodeType !== 1) return;
        const tag = (node.tagName || '').toUpperCase();
        if (tag === 'BR') {
          chunks.push('\\n');
          return;
        }
        const cls = typeof node.className === 'string' ? node.className : '';
        if (
          node.hidden ||
          node.getAttribute('aria-hidden') === 'true' ||
          node.getAttribute('role') === 'img' ||
          tag === 'MAT-ICON' ||
          tag === 'SVG' ||
          tag === 'STYLE' ||
          tag === 'SCRIPT' ||
          (cls && iconClassRe.test(cls))
        ) {
          return;
        }
        let isBlock = blockTags.has(tag);
        try {
          const st = getComputedStyle(node);
          if (st && (st.display === 'none' || st.visibility === 'hidden')) return;
          if (st && /^(?:block|flex|grid|list-item|table|table-row|flow-root)$/.test(String(st.display || '').toLowerCase())) {
            isBlock = true;
          }
        } catch {}
        if (isBlock) chunks.push('\\n');
        for (const ch of node.childNodes || []) walk(ch);
        if (isBlock) chunks.push('\\n');
      };
      walk(root);
      return chunks
        .join('')
        .split(/\\r?\\n/)
        .map((l) => l.replace(/\\s+/g, ' ').trim())
        .filter(Boolean);
    };
    const sels = [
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
    const seen = new Set();
    const matches = [];
    for (const sel of sels) {
      for (const item of document.querySelectorAll(sel)) {
        if (!item || seen.has(item)) continue;
        seen.add(item);
        const r = item.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) continue;
        if (item.disabled || item.getAttribute('aria-disabled') === 'true') continue;
        const dtid = String(item.getAttribute('data-test-id') || '').toLowerCase();
        const modeId = String(item.getAttribute('data-mode-id') || '').toLowerCase();
        if (dtid.includes('upsell') || modeId.includes('upsell')) continue;
        const lines = getLines(item);
        const firstLine = lines[0] || '';
        const subEl = item.querySelector && item.querySelector('.sublabel');
        const subLine = subEl ? getLines(subEl).join(' ').trim() : (lines[1] || '');
        const txt = (lines.join(' ') + ' ' + (item.getAttribute('aria-label') || '')).replace(/\\s+/g, ' ').trim();
        if (!txt || upgradeRe.test(txt)) continue;
        const isShortModelSub =
          Boolean(subLine) &&
          subLine.length <= 28 &&
          !/[。！？!?]|\\.(?:\\s|$)/.test(subLine) &&
          !descFirstLineRe.test(firstLine);
        let tier = 99;
        let titleLen = firstLine.length || txt.length;
        if (firstLine && exactAny(firstLine)) {
          tier = 1;
          titleLen = firstLine.length;
        } else if (firstLine && matchesAny(firstLine)) {
          tier = 2;
          titleLen = firstLine.length;
        } else if (isShortModelSub && exactAny(subLine)) {
          tier = 3;
          titleLen = subLine.length;
        } else if (isShortModelSub && matchesAny(subLine)) {
          tier = 4;
          titleLen = subLine.length;
        } else if (!firstLine && matchesAny(txt)) {
          tier = 5;
          titleLen = txt.length;
        } else {
          continue;
        }
        matches.push({ item, tier, titleLen, len: txt.length });
      }
    }
    if (matches.length === 0) return false;
    matches.sort((a, b) => a.tier - b.tier || a.titleLen - b.titleLen || a.len - b.len);
    const chosen = matches[0].item;
    if (chosen.getAttribute('aria-checked') === 'true' || chosen.classList.contains('selected')) {
      return 'already';
    }
    chosen.click();
    return 'clicked';
  })()`;

  const waitForPick = async (needleList, timeoutMs = 1500) => {
    const expr = buildPickOptionExpr(needleList);
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      await sleep(110);
      const res = await cdp.evalJs(expr).catch(() => false);
      if (res) return res;
    }
    return false;
  };

  let picked = await waitForPick([effectiveTarget], parsedTarget.thinkingLevel ? 600 : 1800);

  if (!picked && parsedTarget.thinkingLevel) {
    // Gemini Web 2-step flow: first ensure base model (e.g. Pro), then open `thinking_level` submenu and pick level.
    const baseRes = await waitForPick([parsedTarget.baseModel], 1000);
    if (baseRes === 'clicked') {
      await sleep(360);
      const menuStillOpen = await cdp
        .evalJs(`(() => Array.from(document.querySelectorAll('gem-menu, [role="menu"]')).some((el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; }))()`)
        .catch(() => false);
      if (!menuStillOpen) {
        await cdp.evalJs(checkAndOpenExpr).catch(() => null);
        await sleep(220);
      }
    }
    if (baseRes) {
      const openSubmenuExpr = `(() => {
        const isVis = (el) => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && !el.disabled && el.getAttribute('aria-disabled') !== 'true'; };
        const explicit = document.querySelector('gem-menu-item[value="thinking_level"]');
        if (isVis(explicit)) { explicit.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true })); explicit.click(); return true; }
        for (const el of document.querySelectorAll('gem-menu gem-menu-item[aria-haspopup="true"], .cdk-overlay-container [role="menuitem"][aria-haspopup="true"]')) {
          if (!isVis(el)) continue;
          const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
          if (/(?:思考等级|thinking\\s*level)/i.test(txt)) { el.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true })); el.click(); return true; }
        }
        return false;
      })()`;
      let submenuOpened = false;
      const subDeadline = Date.now() + 1200;
      while (Date.now() < subDeadline) {
        submenuOpened = await cdp.evalJs(openSubmenuExpr).catch(() => false);
        if (submenuOpened) break;
        await sleep(100);
      }
      if (submenuOpened) {
        await sleep(180);
        picked = await waitForPick(parsedTarget.levelAliases, 1500);
      } else if (pageMode !== 'chat') {
        // Existing Task-mode conversations may hide the Chat/Task toggle.
        // If the open model menu has >=2 enabled models, baseModel is already checked,
        // and neither thinking_level submenu nor quota exhaustion hint exists, accept baseModel lock.
        const fallbackInfo = await cdp
          .evalJs(`(() => {
            ${sharedHelpersSource}
            const quotaRe = /(?:用量限额|限额重置|额度已满|已达上限|usage\\s*limit|limit\\s*resets|quota\\s*(?:exceeded|reached)|resets\\s*(?:at|in))/i;
            const upgradeRe = /(?:upgrade|subscribe|升级|订阅)/i;
            const sels = ['gem-menu gem-menu-item', 'gem-menu [role="menuitemradio"]', 'gem-menu [role="menuitem"]', '.cdk-overlay-container [role="menuitemradio"]', '.cdk-overlay-container [role="menuitem"]'];
            const seen = new Set();
            let visibleModelCount = 0;
            let hasThinkingSubmenu = false;
            let hasQuotaHint = false;
            let baseSelected = false;
            for (const sel of sels) {
              for (const item of document.querySelectorAll(sel)) {
                if (!item || seen.has(item)) continue;
                seen.add(item);
                const r = item.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                const val = String(item.getAttribute('value') || '').trim().toLowerCase();
                const txt = (item.innerText || item.textContent || item.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
                if (val === 'thinking_level' || /(?:思考等级|thinking\\s*level)/i.test(txt)) {
                  hasThinkingSubmenu = true;
                  continue;
                }
                const isDisabled = Boolean(item.disabled || item.getAttribute('aria-disabled') === 'true');
                if (isDisabled && quotaRe.test(txt)) {
                  hasQuotaHint = true;
                  continue;
                }
                const dtid = String(item.getAttribute('data-test-id') || '').toLowerCase();
                const modeId = String(item.getAttribute('data-mode-id') || '').toLowerCase();
                if (dtid.includes('upsell') || modeId.includes('upsell') || upgradeRe.test(txt)) continue;
                if (!isDisabled) {
                  visibleModelCount += 1;
                  const checked = item.getAttribute('aria-checked') === 'true' || item.getAttribute('aria-selected') === 'true' || item.classList.contains('selected');
                  if (checked && matchesSingle(txt, parsedTarget.baseModel)) baseSelected = true;
                }
              }
            }
            return { visibleModelCount, hasThinkingSubmenu, hasQuotaHint, baseSelected };
          })()`)
          .catch(() => null);
        if (
          fallbackInfo &&
          fallbackInfo.visibleModelCount >= 2 &&
          fallbackInfo.baseSelected &&
          !fallbackInfo.hasThinkingSubmenu &&
          !fallbackInfo.hasQuotaHint
        ) {
          await dismissMenu();
          await sleep(160);
          const baseOk = await cdp
            .evalJs(`(() => {
              ${sharedHelpersSource}
              const host = document.querySelector('[data-test-id="bard-mode-menu-button"]');
              const btn = host ? ((host.tagName || '').toUpperCase() === 'BUTTON' ? host : host.querySelector('button') || host) : null;
              if (!btn) return false;
              const lbl = ((btn.innerText || btn.textContent || '') + ' ' + (btn.getAttribute('aria-label') || '')).replace(/\\s+/g, ' ').trim();
              return matchesSingle(lbl, parsedTarget.baseModel);
            })()`)
            .catch(() => false);
          if (baseOk) {
            return { ok: true, status: 'task_mode_base_locked', target: parsedTarget.baseModel };
          }
        }
      }
    }
  }

  const dismissMenu = async () => {
    await cdp
      .send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
      .catch(() => {});
    await cdp
      .send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
      .catch(() => {});
    await cdp
      .evalJs(`(() => {
        const isVis = (el) => { if (!el) return false; const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
        for (const bd of document.querySelectorAll('.cdk-overlay-backdrop')) {
          if (isVis(bd)) { try { bd.click(); } catch {} }
        }
      })()`)
      .catch(() => {});
    await sleep(120);
    await cdp
      .evalJs(`(() => {
        const isVis = (el) => {
          if (!el) return false;
          const r = el.getBoundingClientRect();
          return r.width > 0 && r.height > 0 && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
        };
        const stillOpen = Array.from(document.querySelectorAll('gem-menu, [role="menu"]')).some((el) => {
          const r = el.getBoundingClientRect();
          return r.width > 0 && r.height > 0;
        });
        if (!stillOpen) return;
        for (const host of document.querySelectorAll('[data-test-id="bard-mode-menu-button"]')) {
          if (!isVis(host)) continue;
          const inner = (host.tagName || '').toUpperCase() === 'BUTTON' ? host : (host.querySelector && host.querySelector('button'));
          const btn = inner ? (isVis(inner) ? inner : null) : host;
          if (btn) {
            try { btn.click(); } catch {}
            break;
          }
        }
      })()`)
      .catch(() => {});
  };

  if (!picked) {
    const quotaHint = await cdp
      .evalJs(`(() => {
        const quotaRe = /(?:用量限额|限额重置|额度已满|已达上限|usage\\s*limit|limit\\s*resets|quota\\s*(?:exceeded|reached)|resets\\s*(?:at|in))/i;
        const sels = [
          'gem-menu gem-menu-item',
          'gem-menu [role="menuitemradio"]',
          'gem-menu [role="menuitem"]',
          '.cdk-overlay-container [role="menuitemradio"]',
          '.cdk-overlay-container [role="menuitem"]',
        ];
        const seen = new Set();
        for (const sel of sels) {
          for (const item of document.querySelectorAll(sel)) {
            if (!item || seen.has(item)) continue;
            seen.add(item);
            const r = item.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) continue;
            const isDisabled = Boolean(item.disabled || item.getAttribute('aria-disabled') === 'true');
            if (!isDisabled) continue;
            const txt = (item.innerText || item.textContent || item.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
            if (txt && quotaRe.test(txt)) return txt.slice(0, 120);
          }
        }
        return '';
      })()`)
      .catch(() => '');
    await dismissMenu();
    await sleep(120);
    if (quotaHint) {
      return { ok: false, status: 'quota_exhausted', target, quotaHint };
    }
    return { ok: false, status: 'option_not_found', target };
  }
  if (picked === 'already') {
    await dismissMenu();
    return {
      ok: true,
      status: effectiveTarget !== target ? 'task_mode_base_locked' : 'already_locked',
      target: effectiveTarget,
    };
  }

  await sleep(320);
  const verifyRes = await cdp
    .evalJs(`(() => {
      ${sharedHelpersSource}
      const cleanBtnText = (el) => {
        if (!el) return '';
        try {
          const clone = el.cloneNode(true);
          clone.querySelectorAll('mat-icon, svg, [aria-hidden="true"]').forEach((n) => n.remove());
          return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
        } catch {
          return (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
        }
      };
      const knownRe = /(?:^|[^a-z0-9])(?:fast|thinking|pro|flash|ultra|gemini|2\\.5|3\\.0|3\\.1|4\\.0)(?:$|[^a-z0-9])|(?:快速|思考|推理|模型)/i;
      const forbiddenRe = /(?:send|stop|upload|attach|settings|sign\\s*out|delete|share|new\\s*chat|rename|pin|help|feedback|upgrade|subscribe|account|profile|conversation|more\\s*options|发送|停止|上传|附件|设置|退出|删除|分享|新对话|重命名|帮助|反馈|升级|订阅|账号|账户|更多|选项)/i;
      const isVis = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
      };
      const sels = [
        '[data-test-id="bard-mode-menu-button"]',
        'bard-mode-switcher button',
        '[data-test-id*="model-picker" i] button',
        '[data-test-id*="mode-switcher" i] button',
        'button.input-area-switch',
      ];
      let picker = null;
      for (const sel of sels) {
        for (const btn of document.querySelectorAll(sel)) {
          if (!isVis(btn)) continue;
          if (btn.closest('model-response, user-query, nav, aside, mat-dialog-container, [role="dialog"]')) continue;
          if ((btn.tagName || '').toUpperCase() !== 'BUTTON') {
            const inner = btn.querySelector && btn.querySelector('button');
            if (inner) {
              if (!isVis(inner)) continue;
              picker = inner;
            } else {
              picker = btn;
            }
          } else {
            picker = btn;
          }
          break;
        }
        if (picker) break;
      }
      if (!picker) {
        const fallbackSels = [
          'input-container button',
          'input-area-v2 button',
          'header button',
          'top-bar-actions button',
          'main button[aria-haspopup]',
          'main button[aria-expanded]',
        ];
        for (const sel of fallbackSels) {
          for (const btn of document.querySelectorAll(sel)) {
            if (!isVis(btn)) continue;
            if (
              btn.closest(
                'model-response, user-query, nav, aside, mat-dialog-container, [role="dialog"], ' +
                  '[data-test-id*="conversation" i], [data-test-id*="chat-title" i], [data-test-id*="account" i]'
              )
            ) {
              continue;
            }
            if (!btn.hasAttribute('aria-haspopup') && !btn.hasAttribute('aria-expanded')) continue;
            const combined = (cleanBtnText(btn) + ' ' + (btn.getAttribute('aria-label') || '')).trim();
            if (!combined || combined.length > 64 || forbiddenRe.test(combined)) continue;
            if (knownRe.test(combined) || (parsedTarget.baseModel && matchesSingle(combined, parsedTarget.baseModel))) {
              picker = btn;
              break;
            }
          }
          if (picker) break;
        }
      }
      if (!picker) return { matched: false, label: '' };
      const label = (cleanBtnText(picker) + ' ' + (picker.getAttribute('aria-label') || '')).trim();
      return { matched: matchesPickerLabel(label), label };
    })()`)
    .catch(() => ({ matched: false, label: '' }));
  if (!verifyRes || verifyRes.matched !== true) {
    if (!verifyRes || !verifyRes.label) {
      const axVerify = await verifyModelPickerViaAxTree(cdp, {
        targetBaseModel: parsedTarget.baseModel,
      }).catch(() => null);
      if (axVerify && axVerify.label && matchesPickerLabelHost(axVerify.label)) {
        await dismissMenu();
        return {
          ok: true,
          status: effectiveTarget !== target ? 'task_mode_base_locked' : 'switched',
          target: effectiveTarget,
          via: 'axtree',
        };
      }
    }
    await dismissMenu();
    return { ok: false, status: 'verify_failed', target: effectiveTarget, label: (verifyRes && verifyRes.label) || '' };
  }
  await dismissMenu();
  return {
    ok: true,
    status: effectiveTarget !== target ? 'task_mode_base_locked' : 'switched',
    target: effectiveTarget,
  };
}

async function tryAutoApproveInHeadless(cdp) {
  return await cdp
    .evalJs(`(() => {
      const APPROVE_ALWAYS = new Set(['始终允许','总是允许','一律允许','一律允許','始終允許','總是允許','always allow']);
      const APPROVE_ONCE = new Set(['允许一次','仅允许一次','本次允许','允許一次','僅允許一次','allow once','allow this time']);
      const APPROVE_PLAIN = new Set(['允许','允許','allow']);
      const APPROVE_ALWAYS_RE = /^(?:始终|总是|一律|永久|在此对话中(?:始终|总是)?|对此工具(?:始终|总是)?|为本次对话(?:始终|总是)?)(?:允许|同意)/;
      const APPROVE_ALWAYS_EN_RE = /^always\\s+allow\\b/i;
      const APPROVE_ONCE_RE = /^(?:仅?允许(?:一次|本次|此次|此工具|当前操作)|本次允许|仅限此(?:次|对话)允许)/;
      const APPROVE_ONCE_EN_RE = /^allow\\s+(?:once|this\\s+time|for\\s+this\\s+chat|in\\s+this\\s+chat|this\\s+tool)\\b/i;
      const APPROVE_PLAIN_RE = /^(?:允许|同意)(?:使用|运行|执行|调用|访问|继续)?$/;
      const APPROVE_PLAIN_EN_RE = /^allow(?:\\s+(?:use|tool|access|action))?$/i;
      const NEG_RE = /(?:不允许|不允許|拒绝|拒絕|取消|don'?t\\s+allow|do\\s+not\\s+allow|disallow|deny|reject|cancel)/i;
      const REJECT_SET = new Set(['拒绝','拒絕','不允许','不允許','暂不允许','暫不允許','跳过','跳過','停止','否','取消','拒絶','cancel','deny','decline',"don't allow",'do not allow','reject','skip','dismiss','not now','stop']);
      const REJECT_ZH_RE = /^(?:拒绝|拒絕|不允许|不允許|暂不允许|暫不允許|取消|跳过|跳過)/;
      const REJECT_EN_RE = /^(?:cancel|deny|decline|reject|don'?t\\s+allow|do\\s+not\\s+allow|skip|dismiss|not\\s+now)\\b/i;
      const HARD_FORBIDDEN_RE = /(?:删除对话|删除此对话|delete\\s+chat|断开连接|移除连接|disconnect|remove\\s+app|退出登录|sign\\s+out)/i;
      const BROWSER_PERM_RE = /(?:cookie|通知权限|桌面通知|(?:browser\\s+)?notifications?|剪贴板|clipboard|摄像头|camera|麦克风|microphone|位置信息|获取位置|geolocation|蓝牙|bluetooth|\\busb\\b|\\bmidi\\b|弹窗|pop-?ups?|本地网络|local\\s+network|屏幕共享|screen\\s+(?:share|capture|recording))/i;
      const STRONG_MCP_RE = /(?:web\\s*ai\\s*local\\s*mcp|web-ai-local-mcp|local\\s*mcp|\\bmcp\\b|工具调用|调用工具|扩展程序|关联应用|connected\\s+app|search_files|list_files|batch_read|get_pending_task|report_task_done|work_gate|background_job|project_memory|handoff|check_diagnostics|build_context_pack|run_readonly_script|codegraph_explore|save_project_memory|run_command|edit_file|write_file|read_file|tool\\s+call)/i;
      const POSITIVE_RE = /(?:web\\s*ai\\s*local\\s*mcp|web-ai-local-mcp|local\\s*mcp|\\bmcp\\b|工具|tool|扩展|extension|关联应用|connected\\s+app|是否允许|请求使用|请求权限|需要您的许可|需要许可|想要使用|运行|执行|调用|访问|wants?\\s+to\\s+(?:use|run|call|access)|allow\\s+.+\\s+to|confirm\\s+action|permission)/i;
      const ICON_RE = /(?:^|\\s)(?:mat-icon|material-icons|material-symbols|google-symbols|google-material-icons)/;

      const isVis = (el) => {
        if (!el || el.nodeType !== 1 || !el.isConnected) return false;
        for (let cur = el, depth = 0; cur && cur.nodeType === 1 && depth < 24; cur = cur.parentElement, depth++) {
          if (cur.hasAttribute && (cur.hasAttribute('hidden') || cur.getAttribute('aria-hidden') === 'true')) {
            return false;
          }
          const cst = getComputedStyle(cur);
          if (cst.display === 'none' || cst.visibility === 'hidden') return false;
        }
        const st = getComputedStyle(el);
        const inDialog = Boolean(
          el.closest && el.closest('mat-dialog-container, dialog, [role="dialog"], [role="alertdialog"], .cdk-overlay-pane')
        );
        if (parseFloat(st.opacity || '1') <= 0 && !document.hidden && !inDialog) return false;
        if (document.hidden && inDialog) return true;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      };
      const cleanText = (btn) => {
        if (!btn) return '';
        const parts = [];
        const walk = (n) => {
          if (!n) return;
          if (n.nodeType === 3) { parts.push(n.nodeValue || ''); return; }
          if (n.nodeType !== 1) return;
          const tag = (n.tagName || '').toUpperCase();
          const cls = typeof n.className === 'string' ? n.className : '';
          if (n.getAttribute('aria-hidden') === 'true' || n.getAttribute('role') === 'img' || tag === 'MAT-ICON' || tag === 'SVG' || tag === 'STYLE' || tag === 'SCRIPT' || (cls && ICON_RE.test(cls))) return;
          for (const ch of n.childNodes) walk(ch);
        };
        walk(btn);
        let raw = parts.join(' ');
        if (!raw.trim()) raw = btn.innerText || btn.textContent || btn.getAttribute('aria-label') || '';
        return raw.replace(/\\s+/g, ' ').trim();
      };
      const classifyApprove = (label) => {
        const norm = String(label || '').replace(/\\s+/g, ' ').trim().toLowerCase();
        if (!norm || NEG_RE.test(norm)) return 0;
        const compact = /[\\u4e00-\\u9fff]/.test(norm) ? norm.replace(/\\s+/g, '') : norm;
        if (APPROVE_ALWAYS.has(norm) || APPROVE_ALWAYS.has(compact) || APPROVE_ALWAYS_RE.test(compact) || APPROVE_ALWAYS_EN_RE.test(norm)) return 1;
        if (APPROVE_ONCE.has(norm) || APPROVE_ONCE.has(compact) || APPROVE_ONCE_RE.test(compact) || APPROVE_ONCE_EN_RE.test(norm)) return 2;
        if (APPROVE_PLAIN.has(norm) || APPROVE_PLAIN.has(compact) || APPROVE_PLAIN_RE.test(compact) || APPROVE_PLAIN_EN_RE.test(norm)) return 3;
        return 0;
      };
      const isReject = (label) => {
        const norm = String(label || '').replace(/\\s+/g, ' ').trim().toLowerCase();
        if (!norm) return false;
        const compact = /[\\u4e00-\\u9fff]/.test(norm) ? norm.replace(/\\s+/g, '') : norm;
        return REJECT_SET.has(norm) || REJECT_SET.has(compact) || REJECT_ZH_RE.test(compact) || REJECT_EN_RE.test(norm);
      };
      const collectBtns = (root, out, seen = new Set()) => {
        if (!root || seen.has(root)) return;
        seen.add(root);
        if (root.nodeType === 1) {
          const tag = (root.tagName || '').toUpperCase();
          const role = root.getAttribute ? root.getAttribute('role') : null;
          if ((tag === 'BUTTON' || role === 'button') && isVis(root) && !root.disabled && root.getAttribute('aria-disabled') !== 'true') out.push(root);
          if (root.shadowRoot) collectBtns(root.shadowRoot, out, seen);
        }
        const ch = root.children;
        if (ch) for (let i = 0; i < ch.length; i += 1) collectBtns(ch[i], out, seen);
      };
      const parentOrHost = (n) => n ? (n.parentElement || (n.parentNode && n.parentNode.nodeType === 11 ? n.parentNode.host : null)) : null;
      const findContainer = (btn) => {
        const modalSel = 'mat-dialog-container, dialog, [role="dialog"], [role="alertdialog"], .cdk-overlay-pane, [class*="confirmation" i], [class*="permission" i]';
        const stopSel = 'model-response, [data-message-author-role="model"], .response-container, main, chat-window';
        let mc = btn;
        while (mc) {
          if (mc.matches && mc.matches(modalSel)) return mc;
          mc = parentOrHost(mc);
        }
        let cur = parentOrHost(btn);
        let fallback = null;
        for (let d = 0; cur && d < 10; d += 1) {
          if (cur === document.body || cur === document.documentElement) break;
          if (cur.matches && cur.matches(stopSel)) break;
          const vb = [];
          collectBtns(cur, vb);
          if (vb.length >= 2 && vb.length <= 10) {
            const txt = String(cur.innerText || cur.textContent || '').trim();
            if (txt.length >= 4 && txt.length <= 4000) {
              if (vb.some((b) => isReject(cleanText(b) || b.getAttribute('aria-label') || ''))) return cur;
              if (!fallback && POSITIVE_RE.test(txt)) fallback = cur;
            }
          }
          cur = parentOrHost(cur);
        }
        return fallback || (btn.closest && btn.closest('model-response, [data-message-author-role="model"], .response-container')) || parentOrHost(btn);
      };
      const btns = [];
      collectBtns(document.body || document.documentElement, btns);
      const groups = new Map();
      for (const btn of btns) {
        let label = cleanText(btn);
        let pri = classifyApprove(label);
        if (pri === 0) {
          const aria = String(btn.getAttribute('aria-label') || '').trim();
          pri = classifyApprove(aria);
          if (pri > 0) label = aria;
        }
        if (pri === 0) continue;
        const c = findContainer(btn);
        if (!c) continue;
        if (!groups.has(c)) groups.set(c, []);
        groups.get(c).push({ btn, label, pri });
      }
      for (const [c, items] of groups.entries()) {
        const text = String(c.innerText || c.textContent || '').replace(/\\s+/g, ' ').trim().slice(-2400);
        if (!text || HARD_FORBIDDEN_RE.test(text)) continue;
        const allB = [];
        collectBtns(c, allB);
        const hasReject = allB.some((b) => isReject(cleanText(b) || b.getAttribute('aria-label') || ''));
        const hasStrong = STRONG_MCP_RE.test(text);
        if (!hasStrong && BROWSER_PERM_RE.test(text)) continue;
        const hasPos = hasStrong || POSITIVE_RE.test(text);
        items.sort((a, b) => a.pri - b.pri);
        const best = items[0];
        const ok = best.pri === 1 ? (hasStrong || (hasPos && hasReject)) : (hasPos && hasReject);
        if (!ok) continue;
        const clickedMap = (window.__mcpHeadlessApprovedAt ||= new WeakMap());
        const prevClickAt = clickedMap.get(best.btn) || 0;
        if (Date.now() - prevClickAt < 3000) continue;
        clickedMap.set(best.btn, Date.now());
        try { if (typeof best.btn.focus === 'function') best.btn.focus({ preventScroll: true }); } catch {}
        if (typeof PointerEvent === 'function') {
          for (const t of ['pointerdown', 'pointerup']) {
            try { best.btn.dispatchEvent(new PointerEvent(t, { bubbles: true, cancelable: true, view: window, isPrimary: true })); } catch {}
          }
        }
        for (const t of ['mousedown', 'mouseup']) {
          try { best.btn.dispatchEvent(new MouseEvent(t, { bubbles: true, cancelable: true, view: window })); } catch {}
        }
        if (typeof best.btn.click === 'function') best.btn.click();
        return { clicked: true, label: best.label };
      }
      return { clicked: false, label: '' };
    })()`)
    .catch(() => ({ clicked: false, label: '' }));
}

async function performResumeInHeadless({
  url,
  accountId,
  lastFingerprint = '',
  lastFingerprintHash = '',
  pollMode = false,
  lockModel = undefined,
  delegateTaskId = '',
  delegatePrompt = '',
  resumeAttemptId = '',
  observePending = null,
}) {
  if (!GEMINI_URL_RE.test(url)) {
    throw new Error('安全拦截：仅允许监听 https://gemini.google.com/app/... 会话链接');
  }
  if (!ACCOUNT_ID_RE.test(accountId)) {
    throw new Error(`无效的账号 ID: ${accountId}`);
  }
  const expectedConvId = (url.match(/\/app\/([A-Za-z0-9_-]+)/) || [])[1] || '';
  const observedSuffix = observePending?.kind === 'nudge' ? String(delegatePrompt || '').trim()
    : observePending?.kind === 'sentinel' ? RESUME_SUFFIX : '';
  const inspectExpr = buildInspectPageExpr(expectedConvId, observedSuffix);
  // All mutating DOM actions check origin and exact conversation inside the
  // same evaluation. No global keys or text injection on an uncertain page.
  const guarded = cdp => ({
    evalJs: (expr, timeout) => cdp.evalJs(`(() => {
      const match = location.pathname.match(/^\\/(?:u\\/\\d+\\/)?app\\/([A-Za-z0-9_-]+)(?:\\/|$)/);
      if (location.origin !== 'https://gemini.google.com' || !match || match[1] !== ${JSON.stringify(expectedConvId)}) throw new Error('target conversation changed');
      return (${expr});
    })()`, timeout),
    send: async () => { throw new Error('global input disabled for guarded conversation'); },
  });
  const progressMeter = value => ({
    user_turns: Number.isInteger(value.userTurnCount) ? value.userTurnCount : null,
    model_turns: Number.isInteger(value.respCount) ? value.respCount : null,
    visible_chars: Number.isInteger(value.latestTextLen) ? value.latestTextLen : null,
    fingerprint_hash: createHash('sha256').update(String(value.fingerprint || '')).digest('hex'),
  });
  const hasTurnEvidence = (value, before) => Boolean(value && value.onTargetConv && !value.isLogin
    && Number.isInteger(before) && before > 0 && Number.isInteger(value.userTurnCount)
    && value.userTurnCount > before && value.userTurnMatches === true);

  const cleanDelegateId = String(delegateTaskId || '').trim();
  const runAttempt = async (forceSync, allowLiveTab = true) => {
    const existingTab = allowLiveTab && !forceSync && cleanDelegateId ? delegateTabs.get(cleanDelegateId) : null;
    const useLiveTab = Boolean(
      existingTab
      && existingTab.accountId === accountId
      && existingTab.convId === expectedConvId
      && existingTab.cdp
      && existingTab.cdp.ws
      && existingTab.cdp.ws.readyState === WebSocket.OPEN
    );
    let cdp;
    if (useLiveTab) {
      cdp = existingTab.cdp;
      existingTab.lastUsedAt = Date.now();
    } else {
      let entry;
      try {
        entry = await ensureWatcherBrowser(accountId, forceSync);
      } catch (err) {
        if (err && err.code === 'LOGIN_IN_PROGRESS') {
          return { ok: false, reason: 'login_in_progress', error: err.message };
        }
        throw err;
      }
      const target = await waitForTarget(entry.port, 8000);
      cdp = new CdpClient(target.webSocketDebuggerUrl);
      await cdp.connect();
      await applyHumanUserAgent(cdp);
    }
    try {
      const isTargetReady = value => value && value.onTargetConv && value.composerFound
        && !value.isLogin && (value.generating || (value.respCount > 0 && value.latestTextLen > 0));
      let state = null;
      let ready = false;
      if (useLiveTab) {
        await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true }).catch(() => {});
        await cdp.send('Page.bringToFront').catch(() => {});
        state = await cdp.evalJs(inspectExpr).catch(() => null);
        if (!state || !state.onTargetConv || state.isLogin || !state.composerFound) {
          await closeDelegateTab(cleanDelegateId);
          return { _retryWithoutLiveTab: true };
        }
        ready = Boolean(isTargetReady(state));
        // On a live streaming delegate tab, approve any MCP permission prompt immediately
        // even before model response text has rendered (e.g. tool-only turns).
        if (!observePending) {
          const safeLive = guarded(cdp);
          const approvedLive = await tryAutoApproveInHeadless(safeLive);
          if (approvedLive && approvedLive.clicked) {
            await sleep(900);
            return {
              ok: true,
              reason: 'approved_permission',
              label: String(approvedLive.label || ''),
              fingerprint: String(state.fingerprint || ''),
              live_tab: true,
            };
          }
          if (state.generating) {
            return {
              ok: pollMode,
              reason: 'still_generating',
              fingerprint: String(state.fingerprint || ''),
              progress_meter: progressMeter(state),
              live_tab: true,
            };
          }
          if (!ready) {
            const settleDeadline = Date.now() + 2500;
            while (Date.now() < settleDeadline) {
              await sleep(500);
              const approvedRetry = await tryAutoApproveInHeadless(safeLive);
              if (approvedRetry && approvedRetry.clicked) {
                await sleep(900);
                return {
                  ok: true,
                  reason: 'approved_permission',
                  label: String(approvedRetry.label || ''),
                  fingerprint: String(state.fingerprint || ''),
                  live_tab: true,
                };
              }
              const nextState = await cdp.evalJs(inspectExpr).catch(() => null);
              if (!nextState || !nextState.onTargetConv || nextState.isLogin || !nextState.composerFound) {
                await closeDelegateTab(cleanDelegateId);
                return { _retryWithoutLiveTab: true };
              }
              state = nextState;
              if (state.generating) {
                return {
                  ok: pollMode,
                  reason: 'still_generating',
                  fingerprint: String(state.fingerprint || ''),
                  progress_meter: progressMeter(state),
                  live_tab: true,
                };
              }
              if (isTargetReady(state)) {
                ready = true;
                break;
              }
            }
          }
        } else {
          // Read-only pending observation on a live tab: no navigation needed.
          ready = Boolean(state && state.onTargetConv && state.composerFound && !state.isLogin);
        }
      } else {
        await cdp.send('Page.enable');
        await cdp.send('Runtime.enable');
        await cdp.send('Network.enable').catch(() => {});
        await cdp.send('Network.setBlockedURLs', { urls: BLOCKED_MEDIA_URL_PATTERNS }).catch(() => {});
        await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true });
        await cdp.send('Page.bringToFront');
        await cdp.send('Page.navigate', { url });

        // The app can briefly show its home composer while the target route
        // and authenticated conversation hydrate. Never send on that page.
        let bareHomeTicks = 0;
        let retryTargetCount = 0;
        const loadStarted = Date.now();
        let lastRetryAt = loadStarted;
        const loadDeadline = loadStarted + 30000;
        while (Date.now() < loadDeadline) {
          await sleep(800);
          try {
            state = await cdp.evalJs(inspectExpr);
          } catch {
            state = null;  // Navigation destroyed the old execution context.
            continue;
          }
          if (!state) continue;
          if (state.isLogin) {
            return {
              ok: false,
              reason: 'auth_required',
              error: `账号 ${accountId} 无头浏览器未登录或登录态已失效，请在设置面板点击「登录无头账号」完成一次登录`,
            };
          }
          if (expectedConvId && !state.onTargetConv && state.onBareAppHome && state.composerFound) {
            bareHomeTicks += 1;
            if (retryTargetCount < 2 && bareHomeTicks >= 2 && Date.now() - lastRetryAt >= 8000) {
              // Up to two same-account, same-URL recoveries; original 30s deadline is unchanged.
              retryTargetCount += 1;
              lastRetryAt = Date.now();
              bareHomeTicks = 0;
              state = null;
              await cdp.send('Page.navigate', { url }, Math.max(1, loadDeadline - Date.now())).catch(() => {});
            }
            continue;
          }
          bareHomeTicks = 0;
          if (isTargetReady(state)) {
            if (!state.hasSentinel && !state.generating) {
              const prevLen = state.latestTextLen;
              const prevCount = state.respCount;
              await sleep(700);
              const settled = await cdp.evalJs(inspectExpr).catch(() => null);
              state = settled;
              if (!isTargetReady(state)) continue;
              if (state.latestTextLen !== prevLen || state.respCount !== prevCount) {
                await sleep(700);
                state = await cdp.evalJs(inspectExpr).catch(() => null);
                if (!isTargetReady(state)) continue;
              }
            }
            ready = true;
            break;
          }
        }
      }
      if (!ready) {
        if (state && expectedConvId && !state.onTargetConv) {
          return {
            ok: false,
            reason: 'wrong_account_or_missing',
            error: `账号 ${accountId} 等待后仍未进入目标会话（可能暂未加载或会话不可访问），未发送续接消息`,
          };
        }
        if (!observePending && state && !state.isLogin) {
          const approvedBeforeReady = await tryAutoApproveInHeadless(guarded(cdp));
          if (approvedBeforeReady && approvedBeforeReady.clicked) {
            await sleep(900);
            return {
              ok: true,
              reason: 'approved_permission',
              label: String(approvedBeforeReady.label || ''),
              fingerprint: String(state.fingerprint || ''),
              ...(useLiveTab ? { live_tab: true } : {}),
            };
          }
        }
        return { ok: false, reason: state && !state.composerFound ? 'no_composer' : 'load_timeout',
          error: '目标会话尚未加载完成，未发送续接消息' };
      }
      if (observePending) {
        // An earlier click may have happened. This path remains read-only
        // (including model and permissions) until a matching new turn or
        // conversation progression proves the pending ticket is no longer active.
        if (observedSuffix && hasTurnEvidence(state, observePending.user_turns)) {
          return { ok: true, reason: 'resume_observed', resume_attempt: observePending };
        }
        const curFpHash = createHash('sha256').update(String(state.fingerprint || '')).digest('hex');
        const progressedPastSentinel = Boolean(
          observePending.kind === 'sentinel'
          && observePending.fingerprint_hash
          && (
            (curFpHash !== observePending.fingerprint_hash && !state.hasSentinel)
            || (Number.isInteger(observePending.user_turns) && observePending.user_turns > 0
                && Number.isInteger(state.userTurnCount) && state.userTurnCount > observePending.user_turns
                && !state.hasSentinel)
          )
        );
        const unknownResolved = Boolean(
          observePending.kind === 'unknown' && (state.generating || !state.hasSentinel)
        );
        if (progressedPastSentinel || unknownResolved) {
          return {
            ok: true,
            reason: 'resume_observed',
            resume_attempt: observePending,
            cleared_without_resume: true,
          };
        }
        return { ok: false, reason: 'submit_observation_pending', error: '上次续接提交待确认，未重复发送' };
      }
      const liveMeta = useLiveTab ? { live_tab: true } : {};
      const safe = guarded(cdp);
      // 在检查 generating/sentinel 前优先处理内联 MCP 权限确认弹窗（等待权限确认时 Gemini 常仍显示生成中状态）
      const approvedNow = await tryAutoApproveInHeadless(safe);
      if (approvedNow && approvedNow.clicked) {
        await sleep(900);
        return {
          ok: true,
          reason: 'approved_permission',
          label: String(approvedNow.label || ''),
          fingerprint: String(state.fingerprint || ''),
          ...liveMeta,
        };
      }
      let fp = String(state.fingerprint || '');
      if (state.generating) {
        return { ok: pollMode, reason: 'still_generating', fingerprint: fp, progress_meter: progressMeter(state), ...liveMeta };
      }
      let isDelegateNudge = false;
      if (!state.hasSentinel) {
        const cleanDelegateId = String(delegateTaskId || '').trim();
        const cleanDelegatePrompt = String(delegatePrompt || '').trim();
        if (!cleanDelegateId || !cleanDelegatePrompt) {
          return { ok: pollMode, reason: pollMode ? 'idle' : 'no_sentinel', fingerprint: fp, ...liveMeta };
        }
        await sleep(1500);
        const waitingState = await cdp.evalJs(inspectExpr).catch(() => null);
        if (!isTargetReady(waitingState)) {
          return { ok: false, reason: 'conversation_not_ready', error: '目标会话状态尚未确认，未发送续接消息' };
        }
        const approvedLater = await tryAutoApproveInHeadless(safe);
        if (approvedLater && approvedLater.clicked) {
          await sleep(900);
          return {
            ok: true,
            reason: 'approved_permission',
            label: String(approvedLater.label || ''),
            fingerprint: fp,
            ...liveMeta,
          };
        }
        const recheck = await cdp.evalJs(inspectExpr).catch(() => null);
        if (!isTargetReady(recheck)) {
          return { ok: false, reason: 'conversation_not_ready', error: '目标会话状态尚未确认，未发送续接消息' };
        }
        state = recheck;
        fp = String(recheck.fingerprint || '');
        if (recheck.generating) {
          return { ok: pollMode, reason: 'still_generating', fingerprint: fp, progress_meter: progressMeter(state), ...liveMeta };
        }
        isDelegateNudge = !state.hasSentinel;
      }
      if (!isDelegateNudge && fp && ((lastFingerprint && fp === lastFingerprint)
          || (lastFingerprintHash && createHash('sha256').update(fp).digest('hex') === lastFingerprintHash))) {
        return { ok: true, reason: 'already_resumed', fingerprint: fp };
      }
      if (state.composerText && state.composerText.length > 0) {
        return { ok: false, reason: 'draft_present', fingerprint: fp };
      }

      const modelLock = await ensureLockedModelInHeadless(safe, lockModel).catch(() => ({
        ok: false,
        status: 'error',
      }));
      if (!modelLock.ok) {
        return {
          ok: false,
          reason: 'model_lock_blocked',
          status: modelLock.status || 'failed',
          modelLock,
          fingerprint: fp,
          error: `无法切回锁定模型「${modelLock.target || lockModel || process.env.MCP_HEADLESS_LOCK_MODEL || ''}」，已拦截自动续接（${modelLock.status || 'failed'}）`,
        };
      }

      const beforeInput = await cdp.evalJs(inspectExpr).catch(() => null);
      if (!isTargetReady(beforeInput) || beforeInput.generating || beforeInput.composerText) {
        return { ok: false, reason: 'conversation_not_ready', error: '输入前未能确认目标会话处于可续接状态，未发送续接消息' };
      }
      if ((!isDelegateNudge && !beforeInput.hasSentinel) || (isDelegateNudge && beforeInput.hasSentinel)
          || String(beforeInput.fingerprint || '') !== fp) {
        return { ok: false, reason: 'conversation_changed', error: '目标会话已变化，下次巡检重新判断' };
      }

      const clearUnsentLiveDraft = async () => {
        if (!useLiveTab) return;
        const cleared = await safe.evalJs(`(() => {
          const el = ${FIND_GEMINI_COMPOSER_EXPR};
          if (!el) return false;
          el.focus();
          try { document.execCommand('selectAll', false); document.execCommand('delete', false); } catch {}
          if ((el.innerText || el.textContent || '').trim()) {
            el.innerHTML = '';
            el.dispatchEvent(new Event('input', { bubbles: true }));
          }
          return !(el.innerText || el.textContent || '').trim();
        })()`).catch(() => false);
        if (!cleared && cleanDelegateId) {
          await closeDelegateTab(cleanDelegateId);
        }
      };

      const insertText = async (text, requireEmpty) => safe.evalJs(`(() => {
        const el = ${FIND_GEMINI_COMPOSER_EXPR};
        if (!el) return false;
        if (${JSON.stringify(requireEmpty)} && (el.innerText || el.textContent || '').trim()) return false;
        el.focus();
        if (document.activeElement !== el && !el.contains(document.activeElement)) return false;
        return document.execCommand('insertText', false, ${JSON.stringify(text)});
      })()`).catch(() => false);
      let wroteLiveDraft = false;
      let picked = false;
      let suffixText = '';
      let attempt = null;
      try {
        if (!await insertText(`@${APP_MENTION_NAME}`, true)) {
          return { ok: false, reason: 'focus_failed', error: '无法在目标会话输入续接消息，未发送' };
        }
        wroteLiveDraft = useLiveTab;
        // 等待官方 @Web AI Local MCP 联想菜单出现并点击
        const menuDeadline = Date.now() + 5000;
        while (Date.now() < menuDeadline) {
          picked = await safe.evalJs(`(() => {
            const target = ${JSON.stringify(APP_MENTION_NAME.toLowerCase())};
            const sels = [
              '[role="listbox"] [role="option"]',
              '[role="menu"] [role="menuitem"]',
              '.mat-mdc-option',
              '.cdk-overlay-container button',
              '.cdk-overlay-container [role="option"]',
            ];
            for (const sel of sels) {
              for (const item of document.querySelectorAll(sel)) {
                const r = item.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                const txt = (item.innerText || item.textContent || '').trim().toLowerCase();
                if (txt.includes(target)) { item.click(); return true; }
              }
            }
            return false;
          })()`);
          if (picked) break;
          await sleep(150);
        }

        suffixText = isDelegateNudge ? String(delegatePrompt || '').trim() : RESUME_SUFFIX;
        await sleep(picked ? 300 : 180);
        if (!await insertText(` ${suffixText}`, false)) {
          return { ok: false, reason: 'focus_failed', error: '未能完整输入续接消息，未发送' };
        }
        await sleep(300);

        const beforeSend = await cdp.evalJs(inspectExpr).catch(() => null);
        const clean = value => String(value || '').replace(/\s+/g,' ').trim();
        if (!isTargetReady(beforeSend) || beforeSend.generating
            || String(beforeSend.fingerprint || '') !== fp
            || !Number.isInteger(beforeSend.userTurnCount) || beforeSend.userTurnCount <= 0
            || beforeSend.userTurnCount !== state.userTurnCount
            || !clean(beforeSend.composerText).includes(clean(suffixText))) {
          return { ok: false, reason: 'conversation_changed', error: '发送前无法确认目标会话和完整内容，未发送续接消息' };
        }
        attempt = {id: resumeAttemptId, kind: isDelegateNudge ? 'nudge' : 'sentinel',
          user_turns: beforeSend.userTurnCount, fingerprint_hash: createHash('sha256').update(fp).digest('hex')};
        // Entering click path: never clear/re-send on submit_unconfirmed (click reply may be lost).
        wroteLiveDraft = false;
      } finally {
        if (wroteLiveDraft) {
          await clearUnsentLiveDraft();
        }
      }
      let clicked;
      try {
        clicked = await safe.evalJs(`(() => {
          for (const sel of ['button.send-button','button[aria-label*="Send" i]',
              'button[aria-label*="发送"]','button[mattooltip*="Send" i]','button[mattooltip*="发送"]']) {
            for (const btn of document.querySelectorAll(sel)) {
              const r = btn.getBoundingClientRect();
              if (r.width > 0 && r.height > 0 && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true') {
                btn.click();
                return true;
              }
            }
          }
          return false;
        })()`);
      } catch {
        // Click reply can be lost; no Enter or second click.
        return { ok: false, reason: 'submit_unconfirmed', resume_attempt: attempt };
      }
      if (clicked !== true) {
        await clearUnsentLiveDraft();
        return { ok: false, reason: 'send_button_missing', error: '没有可确认的发送按钮，未发送续接消息' };
      }
      const confirmExpr = buildInspectPageExpr(expectedConvId, suffixText);
      const confirmDeadline = Date.now() + 4500;
      let confirmed = false;
      while (Date.now() < confirmDeadline) {
        await sleep(300);
        const post = await cdp.evalJs(confirmExpr).catch(() => null);
        if (hasTurnEvidence(post, attempt.user_turns)) { confirmed = true; break; }
      }
      if (!confirmed) return { ok: false, reason: 'submit_unconfirmed', resume_attempt: attempt };
      return { ok: true, reason: isDelegateNudge ? 'delegate_nudged' : 'resumed',
        pickedMention: !!picked, fingerprint: fp, modelLock, resume_attempt: attempt, ...liveMeta };
    } finally {
      if (!useLiveTab) {
        // 切回 about:blank 释放页面持续渲染占用（无论是否触发发送）
        try {
          await cdp.send('Page.navigate', { url: 'about:blank' }, 4000);
        } catch {}
        cdp.close();
      }
    }
  };

  let first = await runAttempt(false, true);
  if (first && first._retryWithoutLiveTab) {
    if (accountHasKeptSession(accountId)) {
      return { ok: false, reason: 'account_busy', error: '这个号正被一次多轮复审占用', accountId };
    }
    first = await runAttempt(false, false);
  }
  if (!first.ok && first.reason === 'auth_required' && syncExternalCookiesEnabled()) {
    try {
      return await runAttempt(true, false);
    } catch (syncErr) {
      return {
        ok: false,
        reason: 'auth_required',
        error: String(syncErr?.message || first.error || '无头浏览器未登录，请在设置面板点击「登录无头账号」'),
      };
    }
  }
  return first;
}

async function dispatchDelegateTaskInHeadless({ taskId, promptText, mention, attachments, accountId, lockModel = undefined }) {
  if (!ACCOUNT_ID_RE.test(accountId)) {
    throw new Error(`无效的账号 ID: ${accountId}`);
  }
  const cleanTaskId = String(taskId || '').trim();
  const cleanMention = String(mention || APP_MENTION_NAME).trim() || APP_MENTION_NAME;
  const cleanPrompt = String(promptText || '').trim();
  const rawAttachments = Array.isArray(attachments)
    ? attachments.map((p) => String(p || '').trim()).filter(Boolean)
    : [];
  const safeFiles = [];
  for (const p of rawAttachments) {
    let okFile = false;
    try {
      okFile = fs.existsSync(p) && fs.statSync(p).isFile();
    } catch {
      okFile = false;
    }
    if (!okFile) {
      return {
        ok: false,
        reason: 'attachment_missing',
        error: `附件文件不存在或无法读取，已中止投递：${p}`,
      };
    }
    safeFiles.push(p);
  }

  const totalDeadline = Date.now() + 110000;
  const isTimedOut = () => Date.now() >= totalDeadline;

  const runAttempt = async (forceCookieSync) => {
    if (isTimedOut()) {
      return {
        ok: false,
        reason: 'dispatch_timeout',
        failure_stage: 'transport',
        submission_state: 'not_sent',
        error: 'CDP 投递超出总时间预算（110s）',
      };
    }
    let entry;
    try {
      entry = await ensureWatcherBrowser(accountId, forceCookieSync);
    } catch (err) {
      if (err && err.code === 'LOGIN_IN_PROGRESS') {
        return {
          ok: false,
          needs_human: true,
          reason: 'login_in_progress',
          error: err.message || `账号 ${accountId} 正在登录窗口中，请先完成登录并退出登录窗口`,
        };
      }
      throw err;
    }
    if (cleanTaskId && delegateTabs.has(cleanTaskId)) {
      await closeDelegateTab(cleanTaskId);
    }
    const acctTabs = Array.from(delegateTabs.entries())
      .filter(([, t]) => t.accountId === accountId)
      .sort((a, b) => (a[1].lastUsedAt || 0) - (b[1].lastUsedAt || 0));
    while (acctTabs.length >= MAX_DELEGATE_TABS_PER_ACCOUNT) {
      const oldest = acctTabs.shift();
      if (oldest) await closeDelegateTab(oldest[0]);
    }
    const isolatedTarget = cleanTaskId ? await createIsolatedPageTarget(entry.port, 5000) : null;
    const isIsolatedTab = Boolean(isolatedTarget);
    const target = isolatedTarget || (await waitForTarget(entry.port));
    let cdp = null;
    let keepLiveDelegateTab = false;

    try {
      cdp = new CdpClient(target.webSocketDebuggerUrl);
      await cdp.connect();
      await applyHumanUserAgent(cdp);
      await cdp.send('Page.enable');
      await cdp.send('Runtime.enable');
      await cdp.send('DOM.enable');
      await cdp.send('Network.enable');
      await cdp.send('Page.setInterceptFileChooserDialog', { enabled: true }).catch(() => {});
      // Only block fonts/video during dispatch so attachment image previews can render cleanly
      await cdp
        .send('Network.setBlockedURLs', {
          urls: ['*.woff', '*.woff2', '*.ttf', '*.otf', '*.eot', '*.mp4', '*.webm', '*.mp3', '*.wav'],
        })
        .catch(() => {});
      await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true }).catch(() => {});
      await cdp.send('Page.bringToFront').catch(() => {});
      const geminiNavAt = Date.now();
      let initialNavTimedOut = false;
      try {
        await cdp.send('Page.navigate', { url: 'https://gemini.google.com/app' }, Math.min(30000, Math.max(3000, totalDeadline - Date.now())));
      } catch (navErr) {
        if (/超时|timeout/i.test(String(navErr?.message || navErr || ''))) {
          initialNavTimedOut = true;
        } else {
          throw navErr;
        }
      }

      const inspectHomeExpr = `(() => {
        const href = location.href || '';
        const isLogin = /accounts\\.google\\.com/i.test(href)
          || !!document.querySelector('input[type="password"], a[href*="accounts.google.com/ServiceLogin"]');
        const isVis = (el) => {
          if (!el) return false;
          const r = el.getBoundingClientRect();
          if (!(r.width > 0 && r.height > 0)) return false;
          if (typeof getComputedStyle === 'function') {
            try {
              const st = getComputedStyle(el);
              if (st && (st.display === 'none' || st.visibility === 'hidden')) return false;
            } catch {}
          }
          return true;
        };
        const composer = ${FIND_GEMINI_COMPOSER_EXPR};
        const generating = Array.from(document.querySelectorAll(
          'button[aria-label*="Stop" i], button[aria-label*="停止"], button.stop-button'
        )).some(isVis);
        const uploadScopes = Array.from(document.querySelectorAll(
          'input-container, input-area-v2, rich-textarea, uploader, [data-test-id*="upload" i], [data-test-id*="attachment" i], [data-test-id*="file" i], .file-preview, .attachment-preview'
        ));
        const uploading = Array.from(document.querySelectorAll(
          'mat-progress-spinner, mat-spinner, [role="progressbar"], [aria-busy="true"], .uploading, .upload-progress'
        )).some((el) => {
          if (!isVis(el)) return false;
          if (el.closest('bard-sidenav, side-navigation-v2, mat-sidenav, nav, aside, model-response, user-query')) return false;
          if (uploadScopes.length > 0) {
            return uploadScopes.some((scope) => scope.contains(el)) || el.matches('.uploading, .upload-progress');
          }
          return true;
        });
        const sendSels = [
          'button.send-button',
          'button[aria-label*="Send" i]',
          'button[aria-label*="发送"]',
          'button[mattooltip*="Send" i]',
          'button[mattooltip*="发送"]',
        ];
        let sendEnabled = false;
        for (const sel of sendSels) {
          for (const btn of document.querySelectorAll(sel)) {
            const r = btn.getBoundingClientRect();
            if (r.width > 0 && r.height > 0 && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true') {
              sendEnabled = true;
              break;
            }
          }
          if (sendEnabled) break;
        }
        const composerText = composer ? (composer.innerText || composer.textContent || '').trim() : '';
        return { href, isLogin, composerFound: !!composer, generating, uploading, sendEnabled, composerText };
      })()`;

      let state = null;
      const loadReserve = totalDeadline - Date.now() > 43000 ? 35000 : 12000;
      const loadWaitCap = initialNavTimedOut ? 12000 : 28000;
      const loadDeadline = Math.min(totalDeadline - loadReserve, Date.now() + loadWaitCap);
      if (Date.now() >= loadDeadline) {
        return {
          ok: false,
          reason: initialNavTimedOut ? 'navigate_timeout' : 'dispatch_timeout',
          failure_stage: 'navigation',
          submission_state: 'not_sent',
          error: initialNavTimedOut ? 'CDP 导航超时（Page.navigate）' : '等待 Gemini 页面就绪超时',
        };
      }
      while (Date.now() < loadDeadline) {
        await sleep(700);
        try {
          state = await cdp.evalJs(inspectHomeExpr);
        } catch {
          continue;
        }
        if (!state) continue;
        if (state.isLogin) {
          return {
            ok: false,
            needs_human: true,
            reason: 'auth_required',
            error: `账号 ${accountId} 无头浏览器未登录或登录态已失效，请在 /activity 设置面板点击「登录无头账号」完成一次登录`,
          };
        }
        if (state.composerFound) break;
      }
      let activeNavAt = geminiNavAt;
      if ((!state || !state.composerFound) && !isTimedOut() && Date.now() + 20000 < totalDeadline) {
        const useNavigate = !state || !GEMINI_HOME_URL_RE.test(String(state.href || ''));
        const rec = await reloadGeminiHomeAndWait({
          cdp,
          inspectHomeExpr,
          totalDeadline,
          waitBudgetMs: 24000,
          reserveMs: 14000,
          useNavigate,
        });
        if (rec.authRequired) {
          return {
            ok: false,
            needs_human: true,
            reason: 'auth_required',
            failure_stage: 'authentication',
            submission_state: 'not_sent',
            error: `账号 ${accountId} 无头浏览器未登录或登录态已失效，请在 /activity 设置面板点击「登录无头账号」完成一次登录`,
          };
        }
        if (rec.state) state = rec.state;
        if (rec.ok) activeNavAt = rec.reloadAt;
      }
      if (isTimedOut()) {
        return {
          ok: false,
          reason: initialNavTimedOut ? 'navigate_timeout' : 'dispatch_timeout',
          failure_stage: 'navigation',
          submission_state: 'not_sent',
          error: initialNavTimedOut ? 'CDP 导航超时（Page.navigate）' : '等待 Gemini 页面就绪超时',
        };
      }
      if (!state || !state.composerFound) {
        const diagShot = await captureGeminiDebugScreenshot(cdp, 'gemini-no-composer-', accountId);
        const urlNote = state?.href ? `（url=${String(state.href).slice(0, 120)}）` : '';
        return {
          ok: false,
          reason: initialNavTimedOut ? 'navigate_timeout' : 'no_composer',
          failure_stage: 'navigation',
          submission_state: 'not_sent',
          error: `${initialNavTimedOut ? 'CDP 导航超时且重试后仍未找到 Gemini 新对话输入框' : '未找到 Gemini 新对话输入框'}${urlNote}${diagShot}`,
        };
      }

      const clearGeminiComposerDraft = async () => {
        const remaining = totalDeadline - Date.now() - 1500;
        if (remaining < 1000) return false;
        if (await isAxStopVisible(cdp, Math.min(2500, remaining)).catch(() => false)) {
          return false;
        }
        const clearBudget = Math.min(4000, remaining);
        return cdp.evalJs(`(() => {
          if (!(${GEMINI_HOME_URL_RE.toString()}).test(location.href || '')) return false;
          const isVis = (node) => {
            if (!node) return false;
            const r = node.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
          };
          const generating = Array.from(document.querySelectorAll(
            'button[aria-label*="Stop" i], button[aria-label*="停止"], button.stop-button'
          )).some(isVis);
          if (generating) return false;
          const el = ${FIND_GEMINI_COMPOSER_EXPR};
          if (!el) return false;
          const text = (el.innerText || el.textContent || '').trim();
          if (!text) return false;
          el.focus();
          el.click();
          const range = document.createRange();
          range.selectNodeContents(el);
          const sel = window.getSelection();
          if (sel) {
            sel.removeAllRanges();
            sel.addRange(range);
            document.execCommand('delete');
          }
          if ((el.innerText || el.textContent || '').trim()) {
            el.textContent = '';
          }
          el.dispatchEvent(new Event('input', { bubbles: true }));
          return true;
        })()`, clearBudget).catch(() => false);
      };

      // Clear any stale unsent draft auto-restored by Gemini Web on /app before touching model picker
      // (we have not typed the current task's prompt yet, so any composerText here is from an earlier failed attempt).
      if (
        GEMINI_HOME_URL_RE.test(String(state.href || '')) &&
        !state.isLogin &&
        !state.generating &&
        !state.uploading &&
        state.composerText
      ) {
        if (await clearGeminiComposerDraft()) await sleep(300);
      }

      // 输入框出现后页面还在加载模型列表与扩展：像人一样等到模型名出来、且导航后满 10 秒再操作
      await waitForGeminiSettled(cdp, activeNavAt, Math.min(totalDeadline - 28000, Date.now() + 25000));

      let modelLock = await ensureLockedModelInHeadless(cdp, lockModel).catch(() => ({
        ok: false,
        status: 'error',
      }));
      // Only the never-submitted new conversation may recover a missing picker.
      // Recheck identity and the same exact lock; never pick a different model.
      const isFreshHome = (v) => Boolean(
        v && GEMINI_HOME_URL_RE.test(String(v.href || ''))
          && !v.isLogin && !v.generating && !v.uploading && !v.composerText
      );
      if (!modelLock.ok && modelLock.status === 'no_picker' && Date.now() + 18000 < totalDeadline) {
        let preReload = await cdp.evalJs(inspectHomeExpr).catch(() => null);
        if (preReload?.isLogin) {
          return { ok: false, needs_human: true, reason: 'auth_required', failure_stage: 'authentication', submission_state: 'not_sent', error: 'Gemini 登录态需要确认' };
        }
        if (
          preReload &&
          GEMINI_HOME_URL_RE.test(String(preReload.href || '')) &&
          !preReload.generating &&
          !preReload.uploading &&
          preReload.composerText
        ) {
          if (await clearGeminiComposerDraft()) {
            await sleep(250);
            preReload = await cdp.evalJs(inspectHomeExpr).catch(() => preReload);
          }
        }
        if (isFreshHome(preReload)) {
          // Hard-reload once with document-epoch tracking so we never accept stale pre-reload composerFound=true.
          const rec = await reloadGeminiHomeAndWait({
            cdp,
            inspectHomeExpr,
            totalDeadline,
            waitBudgetMs: 22000,
            reserveMs: 12000,
            useNavigate: false,
            requireNewDoc: true,
          });
          if (rec.authRequired) {
            return { ok: false, needs_human: true, reason: 'auth_required', failure_stage: 'authentication', submission_state: 'not_sent', error: 'Gemini 登录态需要确认' };
          }
          if (rec.ok && rec.sawNewDoc && Date.now() < totalDeadline - 8000) {
            await waitForGeminiSettled(cdp, rec.reloadAt, Math.min(totalDeadline - 8000, Date.now() + 20000));
            let fresh = await cdp.evalJs(inspectHomeExpr).catch(() => null);
            if (
              fresh &&
              GEMINI_HOME_URL_RE.test(String(fresh.href || '')) &&
              !fresh.isLogin &&
              !fresh.generating &&
              !fresh.uploading &&
              fresh.composerText
            ) {
              if (await clearGeminiComposerDraft()) {
                await sleep(250);
                fresh = await cdp.evalJs(inspectHomeExpr).catch(() => fresh);
              }
            }
            if (isFreshHome(fresh) && fresh.composerFound && Date.now() < totalDeadline - 3000) {
              modelLock = await ensureLockedModelInHeadless(cdp, lockModel).catch(() => ({ ok: false, status: 'error' }));
            }
          }
        }
      }
      if (!modelLock.ok) {
        const diagNote = modelLock.status === 'no_picker'
          ? await captureGeminiDebugScreenshot(cdp, 'gemini-no-picker-', accountId)
          : '';
        const quotaNote = modelLock.quotaHint ? `；${modelLock.quotaHint}` : '';
        return {
          ok: false,
          reason: 'model_lock_blocked', failure_stage: 'model_settings', submission_state: 'not_sent',
          status: modelLock.status || 'failed',
          modelLock,
          error: `无法切回锁定模型「${modelLock.target || lockModel || process.env.MCP_HEADLESS_LOCK_MODEL || ''}」，已拦截派发（${modelLock.status || 'failed'}${quotaNote}${diagNote}）`,
        };
      }
      // 思考等级必须是「高」；选不上或核对不了就不发，免得用低思考出一份半成品
      const thinking = await ensureGeminiThinkingHigh(cdp).catch((err) => ({ ok: false, error: String(err && err.message) }));
      if (!thinking.ok) {
        return {
          ok: false,
          reason: 'thinking_not_high',
          failure_stage: 'model_settings',
          submission_state: 'not_sent',
          error: `Gemini 网页端没能把思考等级设成「高」，已停止发送（${thinking.error || thinking.state || '未知'}）`,
        };
      }

      // Optional native file attachment upload via CDP DOM.setFileInputFiles
      let attachedCount = 0;
      if (safeFiles.length > 0) {
        const findFileInputNodeId = async () => {
          const doc = await cdp.send('DOM.getDocument', { depth: -1, pierce: true }, 10000);
          const rootId = doc?.root?.nodeId;
          if (!rootId) return 0;
          const q = await cdp
            .send('DOM.querySelectorAll', { nodeId: rootId, selector: 'input[type="file"]' }, 10000)
            .catch(() => ({ nodeIds: [] }));
          const ids = Array.isArray(q?.nodeIds) ? q.nodeIds : [];
          return ids.length > 0 ? ids[ids.length - 1] : 0;
        };

        let fileNodeId = await findFileInputNodeId();
        if (!fileNodeId) {
          // Click Gemini upload / add-files trigger button to mount the hidden file input
          await cdp.evalJs(`(() => {
            const sels = [
              'button[aria-label*="Upload" i]',
              'button[aria-label*="Add file" i]',
              'button[aria-label*="上传"]',
              'button[aria-label*="添加文件"]',
              'button[mattooltip*="Upload" i]',
              'button[mattooltip*="上传"]',
              'uploader button',
              '.upload-card-button',
            ];
            for (const sel of sels) {
              for (const btn of document.querySelectorAll(sel)) {
                const r = btn.getBoundingClientRect();
                if (r.width > 0 && r.height > 0 && !btn.disabled) {
                  btn.click();
                  return true;
                }
              }
            }
            return false;
          })()`).catch(() => false);
          await sleep(600);
          fileNodeId = await findFileInputNodeId();
        }
        if (!fileNodeId) {
          return {
            ok: false,
            needs_human: true,
            reason: 'attach_input_not_found',
            error: '未在 Gemini 网页端找到文件上传控件（input[type="file"]），无法注入附件',
          };
        }
        await cdp.send('DOM.setFileInputFiles', { nodeId: fileNodeId, files: safeFiles }, 15000);
        attachedCount = safeFiles.length;
        // Close any open upload menu overlay cleanly (paired keyDown + keyUp)
        await cdp
          .send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
          .catch(() => {});
        await cdp
          .send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
          .catch(() => {});

        // Poll until attachment upload indicators clear (min 1200ms settle, max 25s bounded by totalDeadline)
        await sleep(1200);
        const uploadDeadline = Math.min(totalDeadline - 8000, Date.now() + 25000);
        while (Date.now() < uploadDeadline) {
          try {
            const upState = await cdp.evalJs(inspectHomeExpr);
            if (upState && !upState.uploading) break;
          } catch {}
          await sleep(500);
        }
      }

      if (isTimedOut()) {
        return { ok: false, reason: 'dispatch_timeout', error: '附件上传阶段超出总时间预算' };
      }

      // Focus composer, mention @<AppName>, insert task prompt, verify insertion, and submit
      const focused = await cdp.evalJs(`(() => {
        const el = ${FIND_GEMINI_COMPOSER_EXPR};
        if (!el) return false;
        el.focus();
        el.click();
        // 同一个标签页重试时上一轮没发出去的草稿还在：先清空，免得「@名字」越叠越多
        if ((el.innerText || '').trim()) {
          const range = document.createRange();
          range.selectNodeContents(el);
          const sel = window.getSelection();
          sel.removeAllRanges();
          sel.addRange(range);
          document.execCommand('delete');
        }
        return true;
      })()`);
      if (!focused) return { ok: false, reason: 'focus_failed', error: '无法聚焦 Gemini 输入框' };

      await sleep(400);
      // 像人一样真按一下「@」键（Shift+2）等菜单弹出，再逐段敲名字让菜单过滤，最后点选
      await cdp.send('Input.dispatchKeyEvent', {
        type: 'keyDown', key: '@', code: 'Digit2', text: '@', unmodifiedText: '2',
        windowsVirtualKeyCode: 50, nativeVirtualKeyCode: 50, modifiers: 8,
      });
      await cdp.send('Input.dispatchKeyEvent', {
        type: 'keyUp', key: '@', code: 'Digit2', windowsVirtualKeyCode: 50, nativeVirtualKeyCode: 50, modifiers: 8,
      });
      await sleep(900);
      // 只敲第一个词（如「Web」）：菜单按它过滤出「Web AI Local MCP」，整名带空格敲进去菜单反而会收起
      await cdp.send('Input.insertText', { text: cleanMention.split(/\s+/)[0] });
      await sleep(1500);

      const pickMentionExpr = `(() => {
        const target = ${JSON.stringify(cleanMention.toLowerCase())};
        const firstWord = target.split(' ')[0];
        const visible = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
        const sels = [
          '[role="listbox"] [role="option"]',
          '[role="menu"] [role="menuitem"]',
          '.mat-mdc-option',
          '.cdk-overlay-container [role="option"]',
          '.cdk-overlay-container button',
          '.cdk-overlay-container li',
          '[class*="mention" i] [role="option"]',
          '[class*="mention" i] li',
          '[class*="mention" i] button',
          '[data-test-id*="mention" i]',
        ];
        const seen = [];
        for (const sel of sels) {
          for (const item of document.querySelectorAll(sel)) {
            if (!visible(item)) continue;
            const txt = (item.innerText || item.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
            if (txt && seen.length < 8) seen.push(txt.slice(0, 60));
            if (txt.includes(target) || (firstWord.length > 2 && txt.startsWith(firstWord) && txt.includes('mcp'))) {
              item.click();
              return { picked: true, label: txt.slice(0, 60) };
            }
          }
        }
        return { picked: false, seen };
      })()`;
      let picked = false;
      let lastSeen = [];
      const menuDeadline = Math.min(totalDeadline - 4000, Date.now() + 10000);
      while (Date.now() < menuDeadline) {
        const res = await cdp.evalJs(pickMentionExpr).catch(() => null);
        if (res && res.picked) {
          picked = true;
          break;
        }
        if (res && Array.isArray(res.seen) && res.seen.length) lastSeen = res.seen;
        await sleep(250);
      }

      // 没点中联想菜单时不放弃：和浏览器里的油猴脚本一样，把「@名字」当正文发出去，Gemini 照样能认出扩展；
      // 留一张截图备查
      let mentionShot = '';
      if (!picked) {
        // 只敲了第一个词：把名字剩下的部分补齐，发出去的是完整的「@Web AI Local MCP」
        const rest = cleanMention.split(/\s+/).slice(1).join(' ');
        if (rest) await cdp.send('Input.insertText', { text: ` ${rest}` }).catch(() => {});
        try {
          const dir = path.join(os.homedir(), '.gemini-local-mcp', 'debug');
          fs.mkdirSync(dir, { recursive: true });
          const img = await cdp.send('Page.captureScreenshot', { format: 'png' }, 10000);
          mentionShot = path.join(dir, `gemini-mention-${accountId}-${Date.now()}.png`);
          fs.writeFileSync(mentionShot, Buffer.from(img.data, 'base64'));
        } catch {}
      }

      await sleep(300);
      await cdp.send('Input.insertText', { text: ` ${cleanPrompt}` });
      await sleep(350);

      // Verify prompt was actually inserted into the composer before clicking Send
      const preSend = await cdp.evalJs(inspectHomeExpr).catch(() => null);
      if (!preSend || !preSend.composerText || (cleanTaskId && !preSend.composerText.includes(cleanTaskId))) {
        if (preSend && GEMINI_HOME_URL_RE.test(String(preSend.href || '')) && !preSend.generating) {
          await clearGeminiComposerDraft();
        }
        return {
          ok: false,
          reason: 'prompt_not_inserted',
          error: '委派提示词未能成功写入 Gemini 输入框，已中止发送',
        };
      }

      // Wait briefly if Send button is still disabled while attachment finishes finalizing
      const sendReadyDeadline = Math.min(totalDeadline - 4000, Date.now() + 8000);
      while (Date.now() < sendReadyDeadline) {
        const chk = await cdp.evalJs(inspectHomeExpr).catch(() => null);
        if (chk && chk.sendEnabled && !chk.uploading) break;
        await sleep(300);
      }

      const clickedSend = await cdp.evalJs(`(() => {
        const sels = [
          'button.send-button',
          'button[aria-label*="Send" i]',
          'button[aria-label*="发送"]',
          'button[mattooltip*="Send" i]',
          'button[mattooltip*="发送"]',
        ];
        for (const sel of sels) {
          for (const btn of document.querySelectorAll(sel)) {
            const r = btn.getBoundingClientRect();
            if (r.width > 0 && r.height > 0 && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true') {
              btn.click();
              return true;
            }
          }
        }
        return false;
      })()`);

      if (!clickedSend) {
        await cdp.send('Input.dispatchKeyEvent', {
          type: 'keyDown',
          key: 'Enter',
          code: 'Enter',
          windowsVirtualKeyCode: 13,
          nativeVirtualKeyCode: 13,
        });
        await cdp.send('Input.dispatchKeyEvent', {
          type: 'keyUp',
          key: 'Enter',
          code: 'Enter',
          windowsVirtualKeyCode: 13,
          nativeVirtualKeyCode: 13,
        });
      }

      // Confirm submission via generating indicator OR concrete /app/<chat_id> URL transition + cleared composer
      const isConcreteChatUrl = (href) => {
        if (!href || !GEMINI_URL_RE.test(href)) return false;
        try {
          const u = new URL(href);
          return /^(?:\/u\/\d+)?\/app\/[A-Za-z0-9_-]{6,}/.test(u.pathname);
        } catch {
          return false;
        }
      };

      const confirmDeadline = Math.min(totalDeadline - 2000, Date.now() + 10000);
      let submitted = false;
      let chatUrl = '';
      let lastPost = null;
      let lastHref = '';
      while (Date.now() < confirmDeadline) {
        await sleep(400);
        try {
          const post = await cdp.evalJs(inspectHomeExpr);
          if (post) {
            lastPost = post;
            if (post.href) lastHref = post.href;
            if (isConcreteChatUrl(post.href)) chatUrl = post.href;
            if (post.generating || (chatUrl && post.composerFound && !post.composerText)) {
              submitted = true;
              break;
            }
          }
        } catch {}
      }
      if (!submitted) {
        return {
          ok: false,
          reason: 'submit_unconfirmed',
          error: '已填入委派消息但未能确认进入生成或会话创建状态，请检查 Gemini 网页端',
        };
      }

      // Wait up to 25s (and extend once up to +30s while still generating) for Gemini Web to assign a concrete
      // /app/<chat_id> URL, auto-approving any immediate MCP permission dialog while settling.
      let urlDeadline = Math.min(totalDeadline - 4000, Date.now() + 25000);
      let extendedUrlWait = false;
      let concreteAt = chatUrl ? Date.now() : 0;
      let approvedDuringDispatch = 0;
      let bounceStreak = 0;
      let evalFailStreak = 0;
      while (Date.now() < urlDeadline) {
        await sleep(450);
        try {
          const approved = await tryAutoApproveInHeadless(cdp);
          if (approved && approved.clicked) approvedDuringDispatch += 1;
        } catch {}
        try {
          const post = await cdp.evalJs(inspectHomeExpr);
          if (post) {
            evalFailStreak = 0;
            lastPost = post;
            if (post.href) lastHref = post.href;
            if (isConcreteChatUrl(post.href)) {
              chatUrl = post.href;
              bounceStreak = 0;
              if (!concreteAt) concreteAt = Date.now();
            } else if (
              !chatUrl &&
              !post.generating &&
              cleanTaskId &&
              post.composerFound &&
              post.composerText &&
              post.composerText.includes(cleanTaskId)
            ) {
              bounceStreak += 1;
              if (bounceStreak >= 2) break;
            } else {
              bounceStreak = 0;
            }
          }
        } catch {
          evalFailStreak += 1;
          if (evalFailStreak >= 3) lastPost = null;
        }
        if (concreteAt && Date.now() - concreteAt >= 2500) break;
        if (
          Date.now() >= urlDeadline &&
          !chatUrl &&
          !extendedUrlWait &&
          lastPost?.generating &&
          totalDeadline - 4000 > Date.now() + 2000
        ) {
          urlDeadline = Math.min(totalDeadline - 4000, Date.now() + 30000);
          extendedUrlWait = true;
        }
      }

      const hasConcreteUrl = isConcreteChatUrl(chatUrl);
      const stillGeneratingNoUrl = !hasConcreteUrl && Boolean(lastPost?.generating);
      if (!hasConcreteUrl && !stillGeneratingNoUrl) {
        const diagShot = totalDeadline - Date.now() >= 4500
          ? await captureGeminiDebugScreenshot(cdp, 'gemini-no-chat-url-', accountId)
          : '';
        const promptStillInComposer = Boolean(
          cleanTaskId &&
          bounceStreak >= 2 &&
          lastPost?.composerFound &&
          lastPost?.composerText &&
          lastPost.composerText.includes(cleanTaskId)
        );
        if (promptStillInComposer) {
          // Clear bounced-back draft after screenshot capture so Gemini Web's profile
          // draft auto-save does not restore this task's prompt into the next dispatch's /app tab.
          await clearGeminiComposerDraft();
        }
        const reportedUrl = lastHref || 'https://gemini.google.com/app';
        return {
          ok: false,
          reason: 'no_concrete_chat_url',
          failure_stage: 'submission',
          submission_state: promptStillInComposer ? 'not_sent' : 'ambiguous',
          chatUrl: reportedUrl,
          error: `CDP 投递后未取得具体会话链接且页面已停止生成（url=${reportedUrl}）${diagShot}`,
        };
      }

      if (isIsolatedTab && cleanTaskId && (hasConcreteUrl || stillGeneratingNoUrl) && cdp.ws && cdp.ws.readyState === WebSocket.OPEN) {
        const convId = hasConcreteUrl ? ((chatUrl.match(/\/app\/([A-Za-z0-9_-]+)/) || [])[1] || '') : '';
        const liveEntry = {
          cdp,
          targetId: target.id,
          accountId,
          chatUrl: hasConcreteUrl ? chatUrl : '',
          convId,
          port: entry.port,
          createdAt: Date.now(),
          lastUsedAt: Date.now(),
        };
        delegateTabs.set(cleanTaskId, liveEntry);
        keepLiveDelegateTab = true;
        cdp.ws.addEventListener('close', () => {
          if (delegateTabs.get(cleanTaskId) === liveEntry) {
            delegateTabs.delete(cleanTaskId);
            syncAccountActiveState(accountId);
          }
        }, { once: true });
      }

      const noUrlDiagShot = (stillGeneratingNoUrl && totalDeadline - Date.now() >= 4500)
        ? await captureGeminiDebugScreenshot(cdp, 'gemini-no-chat-url-', accountId)
        : '';

      return {
        ok: true,
        reason: 'dispatched',
        taskId: cleanTaskId,
        pickedMention: picked,
        ...(picked ? {} : { mentionAsText: true, mentionMenuSeen: lastSeen, mentionShot }),
        attachedCount,
        approvedDuringDispatch,
        chatUrl: hasConcreteUrl ? chatUrl : (lastHref || ''),
        ...(stillGeneratingNoUrl ? { stillGeneratingWithoutUrl: true, diagShot: noUrlDiagShot } : {}),
        modelLock,
        liveDelegateTab: keepLiveDelegateTab,
      };
    } finally {
      if (cdp) {
        try {
          await cdp.send('Page.setInterceptFileChooserDialog', { enabled: false }, 2000);
        } catch {}
      }
      if (!keepLiveDelegateTab) {
        if (isIsolatedTab) {
          try { cdp?.close(); } catch {}
          await closeIsolatedPageTarget(entry.port, target.id);
        } else if (cdp) {
          try {
            await cdp.send('Page.navigate', { url: 'about:blank' }, 4000);
          } catch {}
          try { cdp.close(); } catch {}
        }
      }
    }
  };

  const first = await runAttempt(false);
  if (!first.ok && first.reason === 'auth_required' && syncExternalCookiesEnabled() && !isTimedOut()) {
    try {
      return await runAttempt(true);
    } catch (syncErr) {
      return {
        ok: false,
        needs_human: true,
        reason: 'auth_required',
        error: String(syncErr?.message || first.error || '无头浏览器未登录'),
      };
    }
  }
  return first;
}

const GEMINI_CONCRETE_CHAT_ID_RE = /^https:\/\/gemini\.google\.com\/(?:u\/\d+\/)?app\/([A-Za-z0-9_-]{6,})(?:[?#].*)?$/;

function inspectGeminiSidebarStateInPage(doc, win, clickIfCollapsed = false, forceClickToggle = false) {
  function isVis(el) {
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    const r = el.getBoundingClientRect();
    if (!(r.width > 0 && r.height > 0)) return false;
    if (typeof win.getComputedStyle === 'function') {
      try {
        const st = win.getComputedStyle(el);
        if (st && (st.display === 'none' || st.visibility === 'hidden')) return false;
      } catch {}
    }
    return true;
  }
  function isInMain(el) {
    let cur = el;
    while (cur) {
      const tag = String(cur.tagName || '').toUpperCase();
      const role = typeof cur.getAttribute === 'function' ? String(cur.getAttribute('role') || '').toLowerCase() : '';
      if (
        tag === 'BARD-SIDENAV' ||
        tag === 'SIDE-NAVIGATION-V2' ||
        tag === 'SIDE-NAVIGATION-CONTENT' ||
        tag === 'MAT-SIDENAV' ||
        tag === 'NAV' ||
        role === 'navigation'
      ) {
        return false;
      }
      if (tag === 'MAIN' || role === 'main') return true;
      if (cur.parentElement) cur = cur.parentElement;
      else {
        const root = typeof cur.getRootNode === 'function' ? cur.getRootNode() : null;
        cur = root && root.host ? root.host : null;
      }
    }
    return false;
  }
  function queryAllDeep(root, selector) {
    const out = [];
    const seen = new Set();
    const visit = (node) => {
      if (!node || typeof node.querySelectorAll !== 'function') return;
      for (const el of node.querySelectorAll(selector)) {
        if (!seen.has(el)) {
          seen.add(el);
          out.push(el);
        }
      }
      for (const el of node.querySelectorAll('*')) {
        if (el.shadowRoot) visit(el.shadowRoot);
      }
    };
    visit(root);
    return out;
  }

  let linkCount = 0;
  for (const a of queryAllDeep(doc, 'a[href*="/app/"]')) {
    if (!isVis(a) || isInMain(a)) continue;
    if (a.getBoundingClientRect().left < 360) linkCount++;
  }
  let convCount = 0;
  for (const el of queryAllDeep(doc, '[data-test-id="conversation"], gem-nav-list-item, conversations-list a')) {
    if (!isVis(el) || isInMain(el)) continue;
    if (el.getBoundingClientRect().left < 360) convCount++;
  }

  const toggleSelectors = [
    'button[data-test-id="side-nav-menu-button"]',
    'button[aria-label*="主菜单"], button[aria-label*="主選單"], button[aria-label*="Main menu" i]',
    'button[aria-label*="边栏"], button[aria-label*="侧边"], button[aria-label*="sidebar" i], button[aria-label*="navigation" i]',
    'button[data-test-id="side-nav-sparkle-button"]',
  ];
  let toggleBtn = null;
  for (const sel of toggleSelectors) {
    const found = queryAllDeep(doc, sel).find((b) => isVis(b));
    if (found) {
      toggleBtn = found;
      break;
    }
  }
  if (!toggleBtn) {
    toggleBtn = queryAllDeep(doc, 'button').find((b) => {
      if (!isVis(b)) return false;
      const r = b.getBoundingClientRect();
      if (r.left >= 340 || r.top >= 120) return false;
      const icon = b.querySelector?.('mat-icon, [fonticon]');
      const fi = String(icon?.getAttribute?.('fonticon') || icon?.textContent || '').trim().toLowerCase();
      return fi === 'side_nav' || fi === 'menu' || fi === 'dock_to_right' || fi === 'left_panel_open';
    }) || null;
  }
  let toggleRect = null;
  if (toggleBtn && typeof toggleBtn.getBoundingClientRect === 'function') {
    const tr = toggleBtn.getBoundingClientRect();
    if (
      tr &&
      Number.isFinite(tr.left) &&
      Number.isFinite(tr.top) &&
      Number.isFinite(tr.width) &&
      Number.isFinite(tr.height) &&
      tr.width > 0 &&
      tr.height > 0
    ) {
      toggleRect = { x: Math.round(tr.left + tr.width / 2), y: Math.round(tr.top + tr.height / 2) };
    }
  }

  const navBox = queryAllDeep(
    doc,
    'bard-sidenav, side-navigation-v2, mat-sidenav, [data-test-id="overflow-container"], nav[aria-label]'
  ).find((el) => isVis(el) && el.getBoundingClientRect().left < 40) || null;
  const navWidth = navBox ? Math.round(navBox.getBoundingClientRect().width) : 0;
  const navTag = navBox ? String(navBox.tagName || '').toLowerCase() : '';
  const sampleTestIds = [];
  const seenTestIds = new Set();
  for (const el of queryAllDeep(navBox || doc, '[data-test-id]')) {
    if (sampleTestIds.length >= 8) break;
    if (!isVis(el) || isInMain(el)) continue;
    if (el.getBoundingClientRect().left >= 360) continue;
    const tid = String(el.getAttribute?.('data-test-id') || '').trim();
    if (tid && /^[A-Za-z0-9_-]{1,48}$/.test(tid) && !seenTestIds.has(tid)) {
      seenTestIds.add(tid);
      sampleTestIds.push(tid);
    }
  }
  const toggleAriaExpanded = toggleBtn ? String(toggleBtn.getAttribute('aria-expanded') || '').toLowerCase() : '';
  const toggleAriaLabel = toggleBtn ? String(toggleBtn.getAttribute('aria-label') || '') : '';
  const labelSaysCollapse = /收起|折叠|关闭|Collapse|Close|Hide/i.test(toggleAriaLabel);
  const labelSaysOpen = /打开|展开|显示|Open|Expand|Show/i.test(toggleAriaLabel);

  const expanded =
    linkCount > 0 ||
    toggleAriaExpanded === 'true' ||
    labelSaysCollapse ||
    (navWidth > 120 && toggleAriaExpanded !== 'false' && !labelSaysOpen);

  let clicked = false;
  if (((clickIfCollapsed && !expanded) || forceClickToggle) && toggleBtn) {
    toggleBtn.click();
    clicked = true;
  }
  return {
    linkCount,
    convCount,
    expanded,
    navWidth,
    navTag,
    clicked,
    hasToggle: !!toggleBtn,
    toggleRect,
    toggleAria: toggleAriaLabel.slice(0, 40),
    sampleTestIds,
  };
}

async function cdpClickPoint(cdp, rect, timeoutMs = 4000) {
  if (!rect || !Number.isFinite(rect.x) || !Number.isFinite(rect.y) || rect.x < 0 || rect.y < 0) {
    return false;
  }
  const perStep = Math.max(400, Math.floor(timeoutMs / 3));
  const x = Math.round(rect.x);
  const y = Math.round(rect.y);
  try {
    await cdp.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y, button: 'none', clickCount: 0 }, perStep);
    await cdp.send('Input.dispatchMouseEvent', { type: 'mousePressed', x, y, button: 'left', clickCount: 1 }, perStep);
    await cdp.send('Input.dispatchMouseEvent', { type: 'mouseReleased', x, y, button: 'left', clickCount: 1 }, perStep);
    return true;
  } catch {
    return false;
  }
}

async function runDeleteGeminiChatInPage(doc, win, targetId, budgetMs = 12000, stepMs = 250) {
  const deadline = Date.now() + Math.max(2500, Number(budgetMs) || 12000);
  const baseStep = Math.max(1, Number(stepMs) || 250);
  const sleep = (ms) => {
    const rem = deadline - Date.now();
    if (rem <= 0) return Promise.resolve();
    return new Promise((r) => setTimeout(r, Math.min(ms, rem)));
  };
  const exactPathRe = new RegExp(
    '^(?:/u/\\d+)?/app/' + String(targetId || '').replace(/[.*+?^$()|[\]\\]/g, '\\$&') + '$'
  );

  function isVis(el, checkEnabled = false) {
    if (!el || typeof el.getBoundingClientRect !== 'function') return false;
    const r = el.getBoundingClientRect();
    if (!(r.width > 0 && r.height > 0)) return false;
    if (typeof win.getComputedStyle === 'function') {
      try {
        const st = win.getComputedStyle(el);
        if (st && (st.display === 'none' || st.visibility === 'hidden')) return false;
      } catch {}
    }
    if (checkEnabled && (el.disabled || el.getAttribute?.('aria-disabled') === 'true')) return false;
    return true;
  }

  function cleanBtnText(el) {
    if (!el) return '';
    if (!el.shadowRoot && typeof el.cloneNode === 'function') {
      try {
        const clone = el.cloneNode(true);
        if (typeof clone.querySelectorAll === 'function') {
          clone.querySelectorAll('mat-icon, svg, [aria-hidden="true"]').forEach((n) => n.remove());
        }
        return String(clone.innerText || clone.textContent || '').replace(/\s+/g, ' ').trim();
      } catch {}
    }
    return String(el.innerText || el.textContent || el.getAttribute?.('aria-label') || '')
      .replace(/\s+/g, ' ')
      .trim();
  }

  function matchesLabel(el, re) {
    const txt = cleanBtnText(el);
    const aria = String(el.getAttribute?.('aria-label') || '').replace(/\s+/g, ' ').trim();
    return re.test(txt) || (aria ? re.test(aria) : false);
  }

  function queryAllDeep(root, selector) {
    const out = [];
    const seen = new Set();
    const visit = (node) => {
      if (!node || typeof node.querySelectorAll !== 'function') return;
      for (const el of node.querySelectorAll(selector)) {
        if (!seen.has(el)) {
          seen.add(el);
          out.push(el);
        }
      }
      for (const el of node.querySelectorAll('*')) {
        if (el.shadowRoot) visit(el.shadowRoot);
      }
    };
    visit(root);
    return out;
  }

  function isInMainContent(el) {
    let cur = el;
    while (cur) {
      const tag = String(cur.tagName || '').toUpperCase();
      const role = typeof cur.getAttribute === 'function' ? String(cur.getAttribute('role') || '').toLowerCase() : '';
      if (
        tag === 'BARD-SIDENAV' ||
        tag === 'SIDE-NAVIGATION-V2' ||
        tag === 'SIDE-NAVIGATION-CONTENT' ||
        tag === 'MAT-SIDENAV' ||
        tag === 'NAV' ||
        role === 'navigation'
      ) {
        return false;
      }
      if (tag === 'MAIN' || role === 'main') return true;
      if (cur.parentElement) cur = cur.parentElement;
      else {
        const root = typeof cur.getRootNode === 'function' ? cur.getRootNode() : null;
        cur = root && root.host ? root.host : null;
      }
    }
    return false;
  }

  function matchesTarget(a) {
    try {
      const rawHref = a.getAttribute('href') || '';
      if (!rawHref) return false;
      const u = new URL(rawHref, win.location.origin);
      return u.origin === win.location.origin && exactPathRe.test(u.pathname);
    } catch {
      return false;
    }
  }

  function findTargetLink(root) {
    for (const a of queryAllDeep(root, 'a[href*="/app/"]')) {
      if (!isVis(a) || isInMainContent(a)) continue;
      if (a.getBoundingClientRect().left < 360 && matchesTarget(a)) return a;
    }
    return null;
  }

  function isRowPinned(row) {
    for (const el of queryAllDeep(row, 'mat-icon, [data-test-id*="pin" i], [aria-label]')) {
      if (!isVis(el)) continue;
      const tag = String(el.tagName || '').toUpperCase();
      const dtid = String(el.getAttribute?.('data-test-id') || '').toLowerCase();
      const aria = String(el.getAttribute?.('aria-label') || '').trim();
      if (dtid && (dtid.includes('pinned') || dtid === 'pin-icon')) return true;
      if (aria && /^(已固定|已置顶|已置頂|已釘選|Pinned)$/i.test(aria)) return true;
      if (tag === 'MAT-ICON') {
        const iconTxt = String(el.innerText || el.textContent || '').trim().toLowerCase();
        const fontIcon = String(el.getAttribute?.('fonticon') || '').trim().toLowerCase();
        const matName = String(el.getAttribute?.('data-mat-icon-name') || '').trim().toLowerCase();
        if (
          iconTxt === 'push_pin' || iconTxt === 'keep' ||
          fontIcon === 'push_pin' || fontIcon === 'keep' ||
          matName === 'push_pin' || matName === 'keep'
        ) return true;
      }
    }
    return false;
  }

  function dismissOverlay() {
    const backdrop = queryAllDeep(doc, '.cdk-overlay-backdrop').find((el) => isVis(el))
      || doc.querySelector('.cdk-overlay-backdrop');
    backdrop?.click?.();
  }

  let link = findTargetLink(doc);
  for (let scrollStep = 0; !link && scrollStep < 3 && Date.now() < deadline; scrollStep++) {
    const scroller = queryAllDeep(
      doc,
      'bard-sidenav infinite-scroller, bard-sidenav .overflow-container, side-navigation-v2 infinite-scroller, side-navigation-v2 .overflow-container, [data-test-id="overflow-container"]'
    ).find((el) => isVis(el));
    if (scroller) scroller.scrollTop = (scroller.scrollTop || 0) + 600;
    await sleep(Math.min(550, baseStep * 2 + 50));
    link = findTargetLink(doc);
  }
  if (!link) return { ok: true, deleted: false, reason: 'not_found' };

  const rowStart = link.parentElement || (typeof link.getRootNode === 'function' ? link.getRootNode()?.host : null);
  const row = rowStart?.closest?.('gem-nav-list-item, .conversation-items-container, [data-test-id="conversation"]')
    || rowStart;
  if (!row) return { ok: false, deleted: false, reason: 'row_missing' };

  const rowLinks = queryAllDeep(row, 'a[href*="/app/"]');
  if (!rowLinks.length || rowLinks.some((a) => !matchesTarget(a))) {
    return { ok: false, deleted: false, reason: 'ambiguous_row' };
  }
  if (isRowPinned(row)) {
    return { ok: false, deleted: false, reason: 'chat_pinned' };
  }

  row.scrollIntoView?.({ block: 'center' });
  if (typeof win.MouseEvent === 'function') {
    row.dispatchEvent?.(new win.MouseEvent('mouseenter', { bubbles: true }));
    row.dispatchEvent?.(new win.MouseEvent('mouseover', { bubbles: true }));
  }
  await sleep(Math.min(350, baseStep + 100));

  const moreBtn = queryAllDeep(
    row,
    'button[data-test-id="actions-menu-button"], button.conversation-actions-menu-button, button[aria-label*="更多"], button[aria-label*="More" i], button[aria-label*="选项"], button[aria-label*="options" i]'
  ).find((b) => isVis(b, true));
  if (!moreBtn) return { ok: false, deleted: false, reason: 'more_button_missing' };
  moreBtn.click();

  const UNPIN_RE = /^(取消固定|取消置顶|取消置頂|取消釘選|Unpin)$/i;
  const DELETE_RE = /^(删除|刪除|Delete)$/i;
  const CANCEL_RE = /^(取消|Cancel)$/i;

  let delBtn = null;
  let pinned = false;
  for (let i = 0; i < 8 && Date.now() < deadline; i++) {
    await sleep(baseStep);
    const panes = queryAllDeep(doc, '.cdk-overlay-container [role="menu"], .cdk-overlay-container .mat-mdc-menu-panel, .cdk-overlay-container .cdk-overlay-pane')
      .filter((p) => isVis(p));
    const menuItems = [];
    const seenItems = new Set();
    for (const pane of panes) {
      for (const item of queryAllDeep(pane, '[role="menuitem"], button, a')) {
        if (!seenItems.has(item) && isVis(item)) {
          seenItems.add(item);
          menuItems.push(item);
        }
      }
    }
    if (!menuItems.length) continue;

    if (
      menuItems.some((item) => item.getAttribute?.('data-test-id') === 'unpin-button' || matchesLabel(item, UNPIN_RE))
    ) {
      pinned = true;
      break;
    }
    delBtn = menuItems.find(
      (item) => isVis(item, true) && (item.getAttribute?.('data-test-id') === 'delete-button' || matchesLabel(item, DELETE_RE))
    ) || null;
    if (delBtn) break;
  }
  if (pinned) {
    dismissOverlay();
    return { ok: false, deleted: false, reason: 'chat_pinned' };
  }
  if (!delBtn) {
    dismissOverlay();
    return { ok: false, deleted: false, reason: 'delete_button_missing' };
  }
  delBtn.click();

  let dlg = null;
  for (let i = 0; i < 10 && Date.now() < deadline; i++) {
    await sleep(baseStep);
    const cand = queryAllDeep(doc, 'mat-dialog-container, [role="dialog"], dialog')
      .find((d) => isVis(d) && /删除对话|刪除對話|Delete chat/i.test(cleanBtnText(d)));
    if (cand) {
      dlg = cand;
      break;
    }
  }
  if (!dlg) {
    dismissOverlay();
    return { ok: false, deleted: false, reason: 'confirm_dialog_missing' };
  }

  const dlgBtns = queryAllDeep(dlg, 'button, [role="button"]').filter((b) => isVis(b, true));
  const confirmBtn = dlgBtns.find(
    (b) => b.getAttribute?.('data-test-id') === 'confirm-button' || matchesLabel(b, DELETE_RE)
  );
  if (!confirmBtn) {
    const cancelBtn = dlgBtns.find(
      (b) => b.getAttribute?.('data-test-id') === 'cancel-button' || matchesLabel(b, CANCEL_RE)
    );
    if (cancelBtn) cancelBtn.click();
    else dismissOverlay();
    return { ok: false, deleted: false, reason: 'confirm_button_missing' };
  }
  confirmBtn.click();

  for (let i = 0; i < 16 && Date.now() < deadline; i++) {
    await sleep(Math.min(300, baseStep + 50));
    if (!findTargetLink(doc)) {
      return { ok: true, deleted: true, reason: 'deleted' };
    }
  }
  return { ok: false, deleted: false, reason: 'delete_unconfirmed' };
}

async function deleteGeminiChatInHeadless({ url, accountId }) {
  if (!ACCOUNT_ID_RE.test(accountId)) {
    return { ok: false, deleted: false, reason: 'invalid_account', error: `无效的账号 ID: ${accountId}` };
  }
  const cleanUrl = String(url || '').trim();
  const match = GEMINI_CONCRETE_CHAT_ID_RE.exec(cleanUrl);
  if (!match) {
    return { ok: false, deleted: false, reason: 'invalid_url', error: '仅支持删除具体 /app/<chat_id> 委派会话' };
  }
  const chatId = match[1];
  const totalDeadline = Date.now() + 54000;
  const remainingEvalMs = (capMs = 15000) => Math.min(capMs, totalDeadline - Date.now() - 4500);

  let entry;
  try {
    entry = await ensureWatcherBrowser(accountId, false);
  } catch (err) {
    if (err && err.code === 'LOGIN_IN_PROGRESS') {
      return { ok: false, deleted: false, reason: 'login_in_progress', error: err.message || '登录窗口打开中' };
    }
    throw err;
  }
  const target = await waitForTarget(entry.port);
  const cdp = new CdpClient(target.webSocketDebuggerUrl);
  await cdp.connect();

  try {
    await applyHumanUserAgent(cdp);
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    await cdp.send('Network.enable');
    await cdp.send('Network.setBlockedURLs', { urls: BLOCKED_MEDIA_URL_PATTERNS }).catch(() => {});
    await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true }).catch(() => {});
    await cdp.send('Page.bringToFront').catch(() => {});
    const navBudget = remainingEvalMs(20000);
    if (navBudget < 3000) {
      return { ok: false, deleted: false, reason: 'load_timeout', error: '打开浏览器耗时过长，跳过自动删除', chatId };
    }
    await cdp.send('Page.navigate', { url: 'https://gemini.google.com/app' }, navBudget);

    const readyDeadline = Math.min(totalDeadline - 10000, Date.now() + 18000);
    let loginSince = 0;
    let pageReady = false;
    while (Date.now() < readyDeadline) {
      await sleep(500);
      const stepBudget = remainingEvalMs(5000);
      if (stepBudget < 1000) break;
      const st = await cdp.evalJs(`(() => {
        const href = location.href || '';
        const isLogin = /accounts\\.google\\.com/i.test(href)
          || !!document.querySelector('input[type="password"], a[href*="accounts.google.com/ServiceLogin"]');
        const hasUi = !!document.querySelector('rich-textarea div.ql-editor[contenteditable="true"], button[data-test-id="side-nav-sparkle-button"], button[data-test-id="side-nav-menu-button"], button[aria-label*="主菜单"], button[aria-label*="主選單"], button[aria-label*="边栏"], button[aria-label*="侧边"], button[aria-label*="Main menu" i]');
        return { isLogin, hasUi };
      })()`, stepBudget).catch(() => null);
      if (!st) continue;
      if (st.isLogin && !st.hasUi) {
        if (!loginSince) loginSince = Date.now();
        if (Date.now() - loginSince >= 4000) {
          return { ok: false, deleted: false, reason: 'auth_required', error: '无头浏览器未登录，跳过自动删除', chatId };
        }
        continue;
      }
      if (st.hasUi) {
        pageReady = true;
        break;
      }
    }
    if (!pageReady) {
      return { ok: false, deleted: false, reason: 'load_timeout', error: 'Gemini 首页加载超时，未删除会话', chatId };
    }

    // Inspect sidebar state first: if already expanded, wait briefly for async list render instead of collapsing it
    const inspectSidebarExpr = (clickIfCollapsed, forceClickToggle = false) =>
      `(${inspectGeminiSidebarStateInPage.toString()})(document, window, ${Boolean(clickIfCollapsed)}, ${Boolean(forceClickToggle)})`;

    let sideState = null;
    const preBudget = remainingEvalMs(5000);
    if (preBudget >= 1000) {
      sideState = await cdp.evalJs(inspectSidebarExpr(false, false), preBudget).catch(() => null);
    }

    let forcedToggle = false;
    if (sideState && sideState.expanded && sideState.linkCount === 0) {
      // Cold /app loads hydrate the composer & sidebar container ~4-6s before async history links appear.
      const waitExpandedDeadline = Math.min(totalDeadline - 9500, Date.now() + 12000);
      while (Date.now() < waitExpandedDeadline) {
        await sleep(400);
        const b = remainingEvalMs(4000);
        if (b < 1000) break;
        const st = await cdp.evalJs(inspectSidebarExpr(false, false), b).catch(() => null);
        if (st) sideState = st;
        if (st && (st.linkCount > 0 || !st.expanded)) break;
      }
      // Fallback: if expanded stayed true with 0 links (e.g. collapsed wrapper > 120px misread as expanded
      // or lazy history didn't trigger), nudge-scroll the sidebar container once, then force-click the
      // sidebar toggle (with CDP mouse click fallback); if that collapsed a genuinely open sidebar,
      // click once more to re-open and trigger lazy history hydration.
      if (sideState && sideState.expanded && sideState.linkCount === 0) {
        const nudgeBudget = remainingEvalMs(3000);
        if (nudgeBudget >= 1000) {
          await cdp.evalJs(`(() => {
            const sc = document.querySelector('bard-sidenav infinite-scroller, bard-sidenav .overflow-container, side-navigation-v2 infinite-scroller, side-navigation-v2 .overflow-container, [data-test-id="overflow-container"]');
            if (sc) { sc.scrollTop = 120; sc.dispatchEvent(new Event('scroll', { bubbles: true })); }
            return !!sc;
          })()`, nudgeBudget).catch(() => null);
          await sleep(400);
          const recheckBudget = remainingEvalMs(3000);
          if (recheckBudget >= 1000) {
            const st = await cdp.evalJs(inspectSidebarExpr(false, false), recheckBudget).catch(() => null);
            if (st) sideState = st;
          }
        }
      }
      if (sideState && sideState.expanded && sideState.linkCount === 0 && sideState.hasToggle) {
        const prevNavWidth = Number(sideState.navWidth || 0);
        const forceBudget = remainingEvalMs(5000);
        if (forceBudget >= 1000) {
          forcedToggle = true;
          await cdp.evalJs(inspectSidebarExpr(false, true), forceBudget).catch(() => null);
        }
        await sleep(750);
        const midBudget = remainingEvalMs(4000);
        let afterFirstToggle = midBudget >= 1000
          ? await cdp.evalJs(inspectSidebarExpr(false, false), midBudget).catch(() => null)
          : null;
        if (afterFirstToggle) sideState = afterFirstToggle;
        if (
          afterFirstToggle &&
          afterFirstToggle.linkCount === 0 &&
          afterFirstToggle.expanded &&
          Math.abs(Number(afterFirstToggle.navWidth || 0) - prevNavWidth) <= 20 &&
          afterFirstToggle.toggleRect
        ) {
          const cdpBudget = remainingEvalMs(4000);
          if (cdpBudget >= 1200) {
            await cdpClickPoint(cdp, afterFirstToggle.toggleRect, cdpBudget);
            await sleep(750);
            const postCdpBudget = remainingEvalMs(4000);
            if (postCdpBudget >= 1000) {
              const st = await cdp.evalJs(inspectSidebarExpr(false, false), postCdpBudget).catch(() => null);
              if (st) {
                afterFirstToggle = st;
                sideState = st;
              }
            }
          }
        }
        if (
          afterFirstToggle &&
          afterFirstToggle.linkCount === 0 &&
          afterFirstToggle.hasToggle &&
          (!afterFirstToggle.expanded || (prevNavWidth > 120 && afterFirstToggle.navWidth < prevNavWidth - 40))
        ) {
          const reopenBudget = remainingEvalMs(5000);
          if (reopenBudget >= 1000) {
            await cdp.evalJs(inspectSidebarExpr(false, true), reopenBudget).catch(() => null);
          }
          await sleep(650);
          const verifyOpenBudget = remainingEvalMs(3500);
          const afterReopen = verifyOpenBudget >= 1000
            ? await cdp.evalJs(inspectSidebarExpr(false, false), verifyOpenBudget).catch(() => null)
            : null;
          if (afterReopen) sideState = afterReopen;
          if (afterReopen && afterReopen.linkCount === 0 && !afterReopen.expanded && afterReopen.toggleRect) {
            const cdpReopenBudget = remainingEvalMs(4000);
            if (cdpReopenBudget >= 1200) {
              await cdpClickPoint(cdp, afterReopen.toggleRect, cdpReopenBudget);
            }
          }
        }
        const forceDeadline = Math.min(totalDeadline - 8500, Date.now() + 8000);
        while (Date.now() < forceDeadline) {
          if (sideState && sideState.linkCount > 0) break;
          await sleep(400);
          const b = remainingEvalMs(4000);
          if (b < 1000) break;
          const st = await cdp.evalJs(inspectSidebarExpr(false, false), b).catch(() => null);
          if (st) sideState = st;
          if (st && st.linkCount > 0) break;
        }
      }
    }

    if (!forcedToggle && (!sideState || (sideState.linkCount === 0 && !sideState.expanded))) {
      const clickBudget = remainingEvalMs(5000);
      if (clickBudget >= 1000) {
        await cdp.evalJs(inspectSidebarExpr(true, false), clickBudget).catch(() => null);
      }
      const listDeadline = Math.min(totalDeadline - 8500, Date.now() + 10000);
      let cdpRetryAttempted = false;
      let jsRetryAttempted = false;
      const collapsedStartedAt = Date.now();
      while (Date.now() < listDeadline) {
        await sleep(400);
        const b = remainingEvalMs(4000);
        if (b < 1000) break;
        const st = await cdp.evalJs(inspectSidebarExpr(false, false), b).catch(() => null);
        if (st) sideState = st;
        if (st && st.linkCount > 0) break;
        // If sidebar stayed collapsed after the initial JS click (e.g. Angular hadn't hydrated
        // the sidenav listener yet or synthetic .click() was ignored), retry with a real CDP
        // mouse click once, then one final JS click fallback.
        const elapsed = Date.now() - collapsedStartedAt;
        if (st && !st.expanded && st.hasToggle) {
          if (!cdpRetryAttempted && elapsed >= 1200 && st.toggleRect) {
            cdpRetryAttempted = true;
            const cdpBudget = remainingEvalMs(4000);
            if (cdpBudget >= 1200) {
              await cdpClickPoint(cdp, st.toggleRect, cdpBudget);
            }
          } else if (!jsRetryAttempted && elapsed >= 3000) {
            jsRetryAttempted = true;
            const retryBudget = remainingEvalMs(4000);
            if (retryBudget >= 1000) {
              await cdp.evalJs(inspectSidebarExpr(true, false), retryBudget).catch(() => null);
            }
          }
        }
      }
    }

    if (!sideState || sideState.linkCount === 0) {
      let screenshotName = '';
      const shotBudget = remainingEvalMs(5000);
      if (shotBudget >= 3000) {
        const shotNote = await captureGeminiDebugScreenshot(cdp, 'gemini-sidebar-not-loaded-', accountId, shotBudget);
        const m = shotNote ? /([^\s/\\]+\.png)\s*$/.exec(shotNote) : null;
        if (m) screenshotName = m[1];
      }
      return {
        ok: false,
        deleted: false,
        reason: 'sidebar_not_loaded',
        error: 'Gemini 侧边栏历史列表尚未加载完成，暂不判定为不存在',
        chatId,
        sidebarDiag: sideState
          ? {
              expanded: sideState.expanded,
              navWidth: sideState.navWidth,
              navTag: sideState.navTag || '',
              hasToggle: sideState.hasToggle,
              convCount: sideState.convCount || 0,
              toggleAria: sideState.toggleAria || '',
              sampleTestIds: Array.isArray(sideState.sampleTestIds) ? sideState.sampleTestIds.slice(0, 8) : [],
              screenshot: screenshotName,
            }
          : (screenshotName ? { screenshot: screenshotName } : null),
      };
    }

    const deleteEvalBudget = remainingEvalMs(14000);
    if (deleteEvalBudget < 4000) {
      return { ok: false, deleted: false, reason: 'load_timeout', error: '剩余时间不足，跳过自动删除', chatId };
    }
    const internalBudgetMs = Math.max(2500, deleteEvalBudget - 1500);
    const openDeleteResult = await cdp.evalJs(
      `(${runDeleteGeminiChatInPage.toString()})(document, window, ${JSON.stringify(chatId)}, ${internalBudgetMs})`,
      deleteEvalBudget
    );

    return { ...(openDeleteResult || { ok: false, deleted: false, reason: 'eval_empty' }), chatId };
  } finally {
    try {
      await cdp.send('Page.navigate', { url: 'about:blank' }, 3500);
    } catch {}
    cdp.close();
  }
}

// 附件路径检查：只收绝对路径的常规文件，最多 6 个（首轮发送与追问共用）
function validateAttachmentList(attachments) {
  const safeFiles = [];
  if (Array.isArray(attachments)) {
    for (const raw of attachments.slice(0, 6)) {
      const p = String(raw || '').trim();
      if (!p) continue;
      if (!path.isAbsolute(p)) {
        return { ok: false, reason: 'attachment_missing', error: `附件路径必须为绝对路径：${p}` };
      }
      let st = null;
      try {
        st = fs.statSync(p);
      } catch {}
      if (!st || !st.isFile()) {
        return { ok: false, reason: 'attachment_missing', error: `附件文件不存在或不是常规文件：${p}` };
      }
      safeFiles.push(p);
    }
  }
  return { ok: true, files: safeFiles };
}

// 每个号第一次往 AI Studio 传图会弹「Start creating with media」上传条款框。
// 同意条款要用户本人拍板：默认不点，取消弹框并返回 blocked，让上层换号或不带图继续；
// 用户明确同意后在 .env 设 MCP_AISTUDIO_ACK_MEDIA_TERMS=1，才替他点「Acknowledge」。
const MEDIA_TERMS_FAILURE = {
  ok: false,
  needs_human: true,
  reason: 'media_terms_required',
  error: '这个号第一次在 AI Studio 传图，要先确认一次上传条款（Acknowledge）；确认后不再弹',
};

async function handleMediaTermsDialog(cdp) {
  const allowAck = process.env.MCP_AISTUDIO_ACK_MEDIA_TERMS === '1';
  return cdp
    .evalJs(`((allowAck) => {
      for (const d of document.querySelectorAll('mat-dialog-container, [role="dialog"], [role="alertdialog"]')) {
        const txt = d.innerText || '';
        if (!/Start creating with media|rights to any images you upload/i.test(txt)) continue;
        const buttons = Array.from(d.querySelectorAll('button'));
        const label = (b) => (b.innerText || '').trim();
        if (allowAck) {
          const ack = buttons.find((b) => ['Acknowledge', '确认', '我知道了'].includes(label(b)));
          if (ack) { ack.click(); return 'acknowledged'; }
        }
        const cancel = buttons.find((b) => ['Cancel', '取消'].includes(label(b)));
        if (cancel) cancel.click();
        return 'blocked';
      }
      return 'none';
    })(${allowAck ? 'true' : 'false'})`)
    .catch(() => 'none');
}

// 把文件挂进 AI Studio 输入框（首轮发送与追问共用）
async function attachAistudioFiles(cdp, safeFiles) {
  // 点「上传」按钮时不让系统文件选择框弹出来卡住无头浏览器（追问时页面上可能已关掉拦截）
  await cdp.send('Page.setInterceptFileChooserDialog', { enabled: true }, 5000).catch(() => {});
  try {
    const findFileInputNodeId = async () => {
      const doc = await cdp.send('DOM.getDocument', { depth: -1, pierce: true }, 10000);
      const rootId = doc?.root?.nodeId;
      if (!rootId) return 0;
      const q = await cdp
        .send('DOM.querySelectorAll', { nodeId: rootId, selector: 'input[type="file"]' }, 10000)
        .catch(() => ({ nodeIds: [] }));
      const ids = Array.isArray(q?.nodeIds) ? q.nodeIds : [];
      return ids.length > 0 ? ids[ids.length - 1] : 0;
    };
    let fileNodeId = await findFileInputNodeId();
    if (!fileNodeId) {
      await cdp
        .evalJs(`(() => {
          const sels = [
            'button[aria-label*="Insert" i]',
            'button[aria-label*="Add" i]',
            'button[aria-label*="Upload" i]',
            'button[aria-label*="上传"]',
            'ms-add-media-button button',
          ];
          for (const sel of sels) {
            for (const btn of document.querySelectorAll(sel)) {
              const r = btn.getBoundingClientRect();
              if (r.width > 0 && r.height > 0 && !btn.disabled) {
                btn.click();
                return true;
              }
            }
          }
          return false;
        })()`)
        .catch(() => false);
      await sleep(500);
      fileNodeId = await findFileInputNodeId();
    }
    if (!fileNodeId) {
      return { ok: false, reason: 'attach_input_not_found', error: 'AI Studio 网页端未找到文件上传控件' };
    }
    await cdp.send('DOM.setFileInputFiles', { nodeId: fileNodeId, files: safeFiles }, 15000);
    await sleep(900);
    if ((await handleMediaTermsDialog(cdp)) === 'blocked') return { ...MEDIA_TERMS_FAILURE };
    await cdp
      .send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
      .catch(() => {});
    await cdp
      .send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
      .catch(() => {});
    await sleep(1400);
    return { ok: true, count: safeFiles.length };
  } finally {
    await cdp.send('Page.setInterceptFileChooserDialog', { enabled: false }, 2000).catch(() => {});
  }
}

const AISTUDIO_RUN_LOG = new URL('../logs/aistudio-runs.log', import.meta.url);
/** 每次发送前记一行实际用的模型与工具开关，查「为什么跑在别的模型上」时看 logs/aistudio-runs.log；超过 256 KB 从头写 */
function noteAistudioRun(accountId, model, tools) {
  try {
    fs.mkdirSync(new URL('../logs/', import.meta.url), { recursive: true });
    const line = `${new Date().toISOString()} ${accountId} model=${model} tools=${JSON.stringify(tools)}\n`;
    let size = 0;
    try { size = fs.statSync(AISTUDIO_RUN_LOG).size; } catch {}
    if (size > 256 * 1024) fs.writeFileSync(AISTUDIO_RUN_LOG, line);
    else fs.appendFileSync(AISTUDIO_RUN_LOG, line);
  } catch {}
}

/** 右侧运行设置里当前模型卡片上的名字，读不到返回空串 */
async function readAistudioModelLabel(cdp) {
  return cdp
    .evalJs(`(() => {
      const sels = ['button.model-selector-card', 'ms-model-selector button', 'ms-model-selector-v3 button',
        '[data-test-id*="model-selector" i] button'];
      for (const sel of sels) {
        for (const btn of document.querySelectorAll(sel)) {
          const r = btn.getBoundingClientRect();
          const text = (btn.innerText || btn.textContent || '').replace(/\\s+/g, ' ').trim();
          if (r.width > 0 && r.height > 0 && text) return text;
        }
      }
      return '';
    })()`)
    .catch(() => '');
}

function envSwitch(name, fallback) {
  const raw = String(process.env[name] ?? '').trim().toLowerCase();
  if (!raw) return fallback;
  return !/^(?:0|off|false|no)$/.test(raw);
}

/**
 * 按开关表拨运行设置里的工具开关，拨完再读一遍核对。
 * 返回 { result: [{ key, status, on }], groundingStillOn }；找不到某个开关不算失败（页面改版时照常发送）。
 */
async function applyAistudioToolToggles(cdp) {
  const wanted = [
    { key: 'grounding', re: 'grounding with google search|google\\s*搜索', on: envSwitch('MCP_AISTUDIO_GROUNDING', true) },
    { key: 'code_execution', re: 'code execution|代码执行', on: envSwitch('MCP_AISTUDIO_CODE_EXECUTION', true) },
    { key: 'url_context', re: 'url context|url\\s*上下文|网址上下文', on: envSwitch('MCP_AISTUDIO_URL_CONTEXT', false) },
  ];
  const pass = (mode) =>
    cdp
      .evalJs(`(() => {
        const wanted = ${JSON.stringify(wanted)};
        const mode = ${JSON.stringify(mode)};
        const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
        const clean = (t) => String(t || '').replace(/\\s+/g, ' ').trim();
        if (mode === 'expand') {
          // 工具区收起时点开：标题是「Tools / 工具」，图标字和计数角标不算
          const head = Array.from(document.querySelectorAll('[aria-expanded="false"]')).find((el) => {
            if (!vis(el)) return false;
            const copy = el.cloneNode(true);
            copy.querySelectorAll('mat-icon, .material-symbols-outlined, .material-icons, [aria-hidden="true"]').forEach((n) => n.remove());
            const label = clean(el.getAttribute('aria-label')) || clean(copy.textContent);
            return /^(?:tools|工具)(?:\\s|\\d|\\(|$)/i.test(label);
          });
          if (head) head.click();
          return { expanded: Boolean(head), out: [] };
        }
        const switches = Array.from(document.querySelectorAll('[role="switch"]')).filter(vis);
        // 开关自己的名字：先看 aria-label / aria-labelledby，再往上找只含这一个开关的那一行的字
        const ownLabel = (sw) => {
          const parts = [sw.getAttribute('aria-label')];
          for (const id of String(sw.getAttribute('aria-labelledby') || '').split(/\\s+/)) {
            const el = id && document.getElementById(id);
            if (el) parts.push(el.textContent);
          }
          return clean(parts.join(' '));
        };
        const rowLabel = (sw) => {
          let n = sw.parentElement;
          let text = '';
          for (let i = 0; i < 6 && n; i += 1) {
            if (Array.from(n.querySelectorAll('[role="switch"]')).filter(vis).length > 1) break;
            text = clean(n.textContent);
            n = n.parentElement;
          }
          return text;
        };
        const used = new Set();
        const out = [];
        for (const w of wanted) {
          const re = new RegExp(w.re, 'i');
          let hit = switches.find((sw) => !used.has(sw) && re.test(ownLabel(sw)));
          if (!hit) hit = switches.find((sw) => !used.has(sw) && re.test(rowLabel(sw)));
          if (!hit) { out.push({ key: w.key, status: 'not_found' }); continue; }
          used.add(hit);
          const on = hit.getAttribute('aria-checked') === 'true';
          if (on === w.on) { out.push({ key: w.key, status: 'ok', on }); continue; }
          const disabled = hit.disabled || hit.getAttribute('aria-disabled') === 'true';
          if (mode === 'apply' && !disabled) { hit.click(); out.push({ key: w.key, status: 'clicked', on }); }
          else out.push({ key: w.key, status: disabled ? 'disabled' : 'mismatch', on });
        }
        return { expanded: false, out };
      })()`)
      .catch(() => ({ expanded: false, out: [] }));
  let first = await pass('apply');
  // 一个工具开关都没找到：多半是工具区收起了，点开再来一遍
  if (first.out.length && first.out.every((r) => r.status === 'not_found')) {
    const opened = await pass('expand');
    if (opened.expanded) {
      await sleep(500);
      first = await pass('apply');
    }
  }
  if (first.out.some((r) => r.status === 'clicked')) await sleep(600);
  const check = await pass('check');
  // 核对那一遍读不到时按拨之前看到的算，宁可拦下也不带着搜索开关发出去
  const grounding = check.out.find((r) => r.key === 'grounding') || first.out.find((r) => r.key === 'grounding');
  // 只有要求关掉搜索（MCP_AISTUDIO_GROUNDING=0）却还开着时才拦；默认开着搜索，拨不开也照常发送
  return { result: check.out, groundingStillOn: Boolean(!wanted[0].on && grounding && grounding.on) };
}

function buildAiStudioInspectExpr() {
  return `(() => {
    const href = location.href;
    const isLogin =
      href.includes('accounts.google.com') ||
      href.includes('ServiceLogin') ||
      Boolean(document.querySelector('input[type="password"]'));
    const actuallyVisible = (el, { allowSelfAriaHidden = false } = {}) => {
      if (!el || el.isConnected === false) return false;
      const rect = el.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return false;
      for (let n = el; n; n = n.parentElement || n.getRootNode?.()?.host || null) {
        if (n.hidden) return false;
        if (!(allowSelfAriaHidden && n === el) && n.getAttribute?.('aria-hidden') === 'true') return false;
        const style = getComputedStyle(n);
        if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse'
            || (style.opacity !== '' && style.opacity != null && Number(style.opacity) <= 0)) return false;
      }
      return true;
    };
    const quotaRe = /(?:quota\\s*exceeded|rate\\s*limit|resource\\s*exhausted|daily\\s*limit|too\\s*many\\s*requests|reached\\s*(?:your|the)\\s*limit|exceeded\\s*your\\s*current\\s*quota|超出配额|额度已用完|今日额度|请求过于频繁|已达到(?:此模型的)?(?:每日|速率)?(?:请求)?上限|每日限额)/i;
    const errorBanners = Array.from(
      document.querySelectorAll(
        '[role="alert"], .mat-mdc-snack-bar-label, .error-message, ms-error-banner, mat-dialog-container'
      )
    )
      .filter((el) => {
        if (el.closest('ms-chat-turn, ms-prompt-input-wrapper, ms-autosize-textarea')) return false;
        return actuallyVisible(el);
      })
      .map((el) => (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim())
      .filter(Boolean);
    const quotaHit = errorBanners.find((t) => quotaRe.test(t)) || '';
    // Match only short UI failure notices, never arbitrary model prose or
    // pasted code. The visible inline internal-error turn is not a quota hit.
    const classifyGenerationError = value => {
      const text = String(value || '')
        .replace(/\\s+/g, ' ')
        .replace(/^error(?:_outline)?\\s+/i, '')
        .replace(/^(?:failed\\s+to\\s+generate\\s+content|无法生成内容|生成内容失败)(?:\\s*[,，:：\\-]\\s*)/i, '')
        .trim();
      if (text.length > 240 || text.startsWith('{') || text.startsWith('\`\`\`')) return '';
      if (/^(?:an internal error has occurred|internal server error|发生内部错误|内部错误)(?:[.!。！]|$)/i.test(text)) return 'internal_error';
      if (/^(?:service(?:\\s+is)?\\s+unavailable|the service is temporarily unavailable|temporarily unavailable|backend error|model\\s+(?:(?:isn['’]t|is\\s+not)\\s+available|is\\s+(?:currently\\s+)?unavailable)(?:\\s+right\\s+now)?|服务暂不可用|模型当前不可用)(?:[.!。！,，:：]|$)/i.test(text)) return 'service_unavailable';
      return '';
    };
    const bannerGenerationError = errorBanners.map(classifyGenerationError).find(Boolean) || '';
    const permRe = /(?:permission\\s*denied|权限遭拒|failed\\s*to\\s*generate\\s*content)/i;
    const explicitPermOnlyRe = /(?:permission\\s*denied|权限遭拒)/i;
    const permHit = errorBanners.find((t) => permRe.test(t) && (!classifyGenerationError(t) || explicitPermOnlyRe.test(t))) || '';

    const composerSels = [
      'textarea[aria-label="Enter a prompt"]',
      'ms-autosize-textarea textarea',
      'textarea[aria-label*="Type something" i]',
      'textarea[aria-label*="prompt" i]',
      'textarea[placeholder*="Type something" i]',
      'textarea[placeholder*="Start typing" i]',
      'main textarea',
      'footer textarea',
      'ms-prompt-input-wrapper textarea',
      '[contenteditable="true"][role="textbox"]',
    ];
    let composer = null;
    for (const sel of composerSels) {
      for (const el of document.querySelectorAll(sel)) {
        if (actuallyVisible(el) && !el.closest('mat-dialog-container, [role="dialog"]')) {
          composer = el;
          break;
        }
      }
      if (composer) break;
    }

    const stopSels = [
      'button[aria-label*="Stop" i]',
      'button[aria-label*="Cancel" i]',
      'button[aria-label*="停止"]',
      'run-button button.stoppable',
      'button.stop-button',
    ];
    let generating = false;
    for (const sel of stopSels) {
      for (const btn of document.querySelectorAll(sel)) {
        if (btn.closest('aside, ms-run-settings, [data-test-id*="settings" i], mat-dialog-container, [role="dialog"]')) continue;
        const aria = (btn.getAttribute('aria-label') || '').toLowerCase();
        if (aria.includes('sequence')) continue;
        if (actuallyVisible(btn) && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true') {
          generating = true;
          break;
        }
      }
      if (generating) break;
    }
    if (!generating) {
      for (const el of document.querySelectorAll('run-button, button.run-button, [role="status"]')) {
        if (el.closest('ms-chat-turn, ms-prompt-input-wrapper, aside, ms-run-settings')) continue;
        if (!actuallyVisible(el)) continue;
        if (/Running\\.\\.\\./.test(el.innerText || el.textContent || '')) {
          generating = true;
          break;
        }
      }
    }
    if (!generating) {
      for (const btn of document.querySelectorAll('run-button button, button.run-button, button[type="submit"], button')) {
        if (btn.closest('aside, ms-run-settings, [data-test-id*="settings" i], mat-dialog-container, [role="dialog"]')) continue;
        if (!actuallyVisible(btn) || btn.disabled || btn.getAttribute('aria-disabled') === 'true') continue;
        const rawTxt = (btn.innerText || btn.textContent || '').trim();
        if (/^(?:progress_activity\\s*)?stop$/i.test(rawTxt) || rawTxt === '停止') {
          generating = true;
          break;
        }
      }
    }

    const extractModelTurnText = (turnEl) => {
      try {
        const clone = turnEl.cloneNode(true);
        clone
          .querySelectorAll(
            'ms-thought-chunk, .thought-container, .thinking-container, [data-test-id*="thought" i], ' +
              'mat-expansion-panel, .turn-footer, ms-turn-footer, .turn-timestamp, .model-run-time-pill, ' +
              '[data-test-id*="timestamp" i], [data-test-id*="elapsed" i], .actions-container, button, ' +
              'mat-icon, .material-symbols-outlined, .material-symbols-rounded, .material-symbols-sharp, .material-icons, .google-symbols, svg'
          )
          .forEach((n) => n.remove());
        return (clone.innerText || clone.textContent || '').trim();
      } catch {
        return (turnEl.innerText || turnEl.textContent || '').trim();
      }
    };
    const extractModelNonErrorTurnText = (turnEl) => {
      try {
        const clone = turnEl.cloneNode(true);
        clone
          .querySelectorAll(
            'ms-thought-chunk, .thought-container, .thinking-container, [data-test-id*="thought" i], ' +
              'mat-expansion-panel, .turn-footer, ms-turn-footer, .turn-timestamp, .model-run-time-pill, ' +
              '[data-test-id*="timestamp" i], [data-test-id*="elapsed" i], .actions-container, button, ' +
              'mat-icon, .material-symbols-outlined, .material-symbols-rounded, .material-symbols-sharp, .material-icons, .google-symbols, svg, ' +
              '.error-message, .turn-error, .model-error, ms-error-banner, ms-error-message, [role="alert"]'
          )
          .forEach((n) => n.remove());
        return (clone.innerText || clone.textContent || '').trim();
      } catch {
        return (turnEl.innerText || turnEl.textContent || '').trim();
      }
    };
    const extractHasModelThought = (turnEl) => {
      try {
        const thoughtNodes = turnEl.querySelectorAll(
          'ms-thought-chunk, .thought-container, .thinking-container, [data-test-id*="thought" i], mat-expansion-panel'
        );
        const staticHeaderRe = /^(?:thoughts?|thinking(?:\\.{0,3}|…|\\s+process)?|thought\\s+for\\s+[\\d.]+\\s*(?:s|sec|secs|seconds|m|min|mins|minutes)|show\\s+thinking|expand\\s+to\\s+view\\s+model\\s+thoughts|正在思考(?:\\.{0,3}|…)?|思考(?:过程|了[\\d.]+秒)?)(?:[:：.…\\s]*)$/i;
        for (const node of thoughtNodes) {
          const clone = node.cloneNode(true);
          clone
            .querySelectorAll('mat-expansion-panel-header, .mat-expansion-panel-header, .thought-header, .thinking-header, button, [role="button"], mat-icon, svg')
            .forEach((n) => n.remove());
          const body = String(clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
          if (body && !staticHeaderRe.test(body)) return true;
        }
        return false;
      } catch {
        return false;
      }
    };

    const modelTurnSels = [
      'ms-chat-turn[data-turn-role="Model"]',
      'ms-chat-turn [data-turn-role="Model"]',
      '[data-turn-role="Model"]',
      '[data-response-author="model"]',
      'ms-chat-turn.model',
      '.chat-turn-container.model',
      '.model-prompt-container',
    ];
    let modelTurns = [];
    for (const sel of modelTurnSels) {
      const found = Array.from(document.querySelectorAll(sel)).filter((el) => {
        return actuallyVisible(el);
      });
      if (found.length > 0) {
        modelTurns = found;
        break;
      }
    }
    const latestTurnEl = modelTurns.length > 0 ? modelTurns[modelTurns.length - 1] : null;
    const latestTurnText = latestTurnEl ? extractModelTurnText(latestTurnEl) : '';
    const latestNonErrorTurnText = latestTurnEl ? extractModelNonErrorTurnText(latestTurnEl) : '';
    const hasModelThought = latestTurnEl ? extractHasModelThought(latestTurnEl) : false;
    const visibleErrorNode = (el) => actuallyVisible(el);
    const visibleErrorIcon = (el) => actuallyVisible(el, { allowSelfAriaHidden: true });
    const hasTurnErrorDom = Boolean(latestTurnEl && (
      Array.from(latestTurnEl.querySelectorAll('.error-message, .turn-error, .model-error, ms-error-banner, ms-error-message, [role="alert"]')).some(visibleErrorNode)
      || Array.from(latestTurnEl.querySelectorAll('mat-icon, .material-symbols-outlined, .material-symbols-rounded, .material-symbols-sharp, .material-icons, .google-symbols')).some(ic =>
        visibleErrorIcon(ic)
        && !ic.closest('button, [role="button"], .turn-footer, ms-turn-footer, .actions-container, ms-thought-chunk, .thought-container, .thinking-container, mat-expansion-panel')
        && /^(?:error|error_outline|warning|warning_amber|report)$/i.test((ic.innerText || ic.textContent || '').trim()))));
    const trimmedTurn = latestTurnText.trim();
    let inlineGenerationError = '';
    const visibleChatTurns = Array.from(document.querySelectorAll('ms-chat-turn')).filter(visibleErrorNode);
    const latestChatTurn = visibleChatTurns[visibleChatTurns.length - 1] || latestTurnEl;
    const latestRole = String(
      latestChatTurn?.getAttribute('data-turn-role')
      || latestChatTurn?.querySelector?.('[data-turn-role]')?.getAttribute('data-turn-role')
      || ''
    ).toLowerCase();
    const isLatestModelTurn = Boolean(
      latestTurnEl
      && latestChatTurn
      && (latestChatTurn === latestTurnEl || Boolean(latestChatTurn.contains?.(latestTurnEl)))
    );
    if (latestChatTurn && latestRole !== 'user' && latestRole !== 'human') {
      const markers = Array.from(latestChatTurn.querySelectorAll(
        '.error-message, .turn-error, .model-error, ms-error-banner, ms-error-message, [role="alert"]'));
      for (const node of markers) {
        if (!actuallyVisible(node)) continue;
        inlineGenerationError = classifyGenerationError(node.innerText || node.textContent || '');
        if (inlineGenerationError) break;
      }
      if (!inlineGenerationError && isLatestModelTurn && hasTurnErrorDom)
        inlineGenerationError = classifyGenerationError(trimmedTurn);
    }
    // Inline errors must belong to the most recent chat turn, not a
    // previous model reply left visible beside a newly submitted user turn.
    const turnSignal = re => {
      if (!latestChatTurn || latestRole === 'user' || latestRole === 'human') return '';
      const onlyUiError = text => text.length < 240 && !text.startsWith('{')
        && !text.startsWith('\`\`\`') && re.test(text);
      for (const node of latestChatTurn.querySelectorAll(
        '.error-message, .turn-error, .model-error, ms-error-banner, ms-error-message, [role="alert"]')) {
        if (!actuallyVisible(node)) continue;
        const text = String(node.innerText || node.textContent || '').trim();
        if (text && onlyUiError(text)) return text;
      }
      return isLatestModelTurn && hasTurnErrorDom && trimmedTurn
        && onlyUiError(trimmedTurn) ? trimmedTurn : '';
    };
    const rawTurnPermHit = turnSignal(permRe);
    const turnPermHit = rawTurnPermHit && (!classifyGenerationError(rawTurnPermHit) || explicitPermOnlyRe.test(rawTurnPermHit))
      ? rawTurnPermHit
      : '';
    const turnQuotaHit = turnSignal(quotaRe);
    return {
      href,
      isLogin,
      quotaHit: turnQuotaHit || quotaHit,
      permHit: turnPermHit || permHit,
      bannerQuotaHit: quotaHit, turnQuotaHit,
      bannerPermHit: permHit, turnPermHit,
      generationError: inlineGenerationError ? {code:inlineGenerationError,scope:'turn'}
        : bannerGenerationError ? {code:bannerGenerationError,scope:'banner'} : null,
      errorBanners: errorBanners.slice(0, 3),
      composerFound: Boolean(composer),
      composerTag: composer ? composer.tagName : '',
      generating,
      modelTurnCount: modelTurns.length,
      latestTurnText,
      latestNonErrorTurnText,
      hasTurnErrorDom,
      hasModelThought,
    };
  })()`;
}

function normalizeUiNoticeText(text) {
  return String(text || '').replace(/\s+/g, ' ').trim();
}

const TURN_META_ONLY_RE =
  /^(?:[:：•·\s]+|[:：•·\s]*(?:\d{1,2}:\d{2}(?:\s*[AP]M)?(?:\s*[•·\-]\s*(?:\d+m\s*)?\d+(?:\.\d+)?\s*(?:s|ms|sec|secs))?|(?:\d+m\s*)?\d+(?:\.\d+)?\s*(?:s|ms|sec|secs))[:：•·\s]*)$/i;

function stripTrailingTurnUiMeta(text) {
  const norm = normalizeUiNoticeText(text);
  if (!norm || norm.length >= 300) return norm;
  if (TURN_META_ONLY_RE.test(norm)) return '';
  return norm
    .replace(
      /(?:(?<=[.。!！?？:：•·])[:：•·\s]{0,16}(?:\d{1,2}:\d{2}(?:\s*[AP]M)?\s*[•·\-]\s*)?(?:\d+m\s*)?\d+(?:\.\d+)?\s*(?:s|ms|sec|secs)|\s+\d{1,2}:\d{2}(?:\s*[AP]M)?\s*[•·\-]\s*(?:\d+m\s*)?\d+(?:\.\d+)?\s*(?:s|ms|sec|secs))$/i,
      ''
    )
    .replace(/[\s:：•·]+$/, '')
    .trim();
}

const PURE_AISTUDIO_UI_ERROR_NOTICE_RE =
  /^(?:(?:error|error_outline)\s+)?(?:failed\s+to\s+generate\s+content(?:\s*[,，:：\-]\s*(?:permission\s+denied|the\s+caller\s+does\s+not\s+have\s+permission|quota\s+exceeded(?:\s*[:：\-]\s*you(?:'ve|\s+have)\s+reached\s+(?:your|the)\s+(?:daily|rate)?\s*limit(?:\s+of\s+requests)?(?:\s+for\s+this\s+model)?(?:\s*[（(]resets?\s+in\s+[\w\s\u4e00-\u9fff:：-]{1,36}[)）])?)?|rate\s+limit(?:\s+exceeded)?|resource\s+exhausted|权限遭拒|超出配额|额度已用完|今日额度已用完|请求过于频繁|资源已耗尽|已达到(?:此模型的)?(?:每日|速率)?(?:请求)?上限(?:\s*[（(][\w\s\u4e00-\u9fff:：-]{1,36}[)）])?|每日限额))?|permission\s+denied|权限遭拒|(?:无法生成内容|生成内容失败)(?:\s*[,，:：\-]\s*(?:权限遭拒|超出配额|额度已用完|今日额度已用完|请求过于频繁|资源已耗尽|已达到(?:此模型的)?(?:每日|速率)?(?:请求)?上限(?:\s*[（(][\w\s\u4e00-\u9fff:：-]{1,36}[)）])?|每日限额))?|quota\s+exceeded(?:\s*[:：\-]\s*you(?:'ve|\s+have)\s+reached\s+(?:your|the)\s+(?:daily|rate)?\s*limit(?:\s+of\s+requests)?(?:\s+for\s+this\s+model)?(?:\s*[（(]resets?\s+in\s+[\w\s\u4e00-\u9fff:：-]{1,36}[)）])?)?|rate\s+limit(?:\s+exceeded)?|resource\s+exhausted|too\s+many\s+requests|you(?:'ve|\s+have)\s+(?:reached\s+(?:your|the)\s+(?:rate\s+|daily\s+)?limit(?:\s+of\s+requests)?(?:\s+for\s+this\s+model)?(?:\s*[（(]resets?\s+in\s+[\w\s\u4e00-\u9fff:：-]{1,36}[)）])?|exceeded\s+your\s+current\s+quota(?:\s*,?\s*please\s+check\s+your\s+plan(?:\s+and\s+billing\s+details)?)?)|超出配额|额度已用完|今日额度已用完|请求过于频繁|已达到(?:此模型的)?(?:每日|速率)?(?:请求)?上限(?:\s*[（(][\w\s\u4e00-\u9fff:：-]{1,36}[)）])?|每日限额)(?:[.,!，。！:：\s]*(?:please\s+(?:try\s+again(?:\s+later)?|select\s+a\s+different\s+model(?:\s*,?\s*or\s+try\s+again\s+(?:later|tomorrow))?|check\s+your\s+(?:account\s+)?permissions?(?:\s+and\s+project\s+settings)?)|try\s+again(?:\s+(?:later|tomorrow))?|请稍后重试|请重试|请切换(?:其他)?模型或明天再试|请检查您的账号权限(?:和项目设置)?))*[.,!，。！\s]*(?:\s+(?:close|dismiss))?$/i;

function hasRealModelTurnOutput(cur, preCount, extraNotice = '') {
  if (!cur || Number(cur.modelTurnCount || 0) <= Number(preCount || 0)) return false;
  if (cur.hasModelThought) return true;
  const rawNonError = cur.latestNonErrorTurnText !== undefined ? cur.latestNonErrorTurnText : cur.latestTurnText;
  const normText = normalizeUiNoticeText(rawNonError);
  if (!normText) return false;
  if (normText.length >= 300) return true;
  if (TURN_META_ONLY_RE.test(normText)) return false;
  const strippedText = stripTrailingTurnUiMeta(normText);
  if (!strippedText) return false;
  // 仅在当前回合明确带有错误 DOM、文本在 UI 提示长度上限内且严格匹配首尾锚定的纯 UI 报错提示、
  // 且与捕获到的 UI 报错提示（剥离尾部时间戳后）完全一致时，才视作纯报错而非模型回复（阻断 mat-icon 兜底路径下混入模型正文）
  if (cur.hasTurnErrorDom && strippedText.length < 240 && PURE_AISTUDIO_UI_ERROR_NOTICE_RE.test(strippedText)) {
    const notices = [cur.turnPermHit, cur.turnQuotaHit, extraNotice]
      .map(stripTrailingTurnUiMeta)
      .filter(Boolean);
    if (notices.some((n) => strippedText === n)) return false;
  }
  return true;
}

async function settleAistudioGeneratingBeforeError({
  initialCur,
  initialNotice = '',
  preCount = 0,
  totalDeadline,
  inspect,
  sleepFn = sleep,
  sawActivity = false,
  sawModelOutput = false,
}) {
  let snap = initialCur;
  let activity = Boolean(sawActivity);
  let modelOutput = Boolean(sawModelOutput);
  const observe = (candidate) => {
    if (!candidate) return;
    if (candidate.generating || Number(candidate.modelTurnCount || 0) > Number(preCount || 0)) {
      activity = true;
    }
    if (hasRealModelTurnOutput(candidate, preCount, initialNotice)) {
      modelOutput = true;
    }
  };
  observe(initialCur);
  for (let s = 0; s < 4 && snap?.generating && Date.now() < totalDeadline; s++) {
    const waitMs = Math.min(900, Math.max(0, totalDeadline - Date.now()));
    if (waitMs > 0) await sleepFn(waitMs);
    if (Date.now() >= totalDeadline) break;
    let next = null;
    try {
      next = await inspect(Math.min(5000, Math.max(1, totalDeadline - Date.now())));
    } catch {
      break;
    }
    if (!next) break;
    snap = next;
    observe(next);
    if (!next.generating) break;
  }
  return { snap, sawActivity: activity, sawModelOutput: modelOutput };
}

function classifyAistudioPermissionFailure({
  cur,
  preCount,
  currentPerm,
  currentBannerPerm = '',
  netFailuresSlice = [],
  sawActivity = false,
  sawModelOutput = false,
  submissionUnknown = false,
}) {
  const permText = String(currentPerm || '');
  const bannerPermText = String(currentBannerPerm || '');
  const combinedPermText = [permText, bannerPermText].filter(Boolean).join(' | ');
  const hasAuthHttpError = (netFailuresSlice || []).some(
    (f) =>
      (f?.status === 401 || f?.status === 403) &&
      /(?:generateaccesstoken|streamgeneratecontent|generatecontent)/i.test(String(f?.url || ''))
  );
  const denied = /permission\s*denied|权限遭拒/i.test(combinedPermText) || hasAuthHttpError;
  const noModelReply = !sawModelOutput && !hasRealModelTurnOutput(cur, preCount, permText);
  const explicitRetryableDenial =
    /(?:please\s+try\s+again|请重试|请检查您的账号权限(?:和项目设置)?|please\s+check\s+your\s+(?:account\s+)?permissions?(?:\s+and\s+project\s+settings)?)/i.test(
      combinedPermText
    ) || hasAuthHttpError;
  const hadActivity = Boolean(
    sawActivity || (cur && Number(cur.modelTurnCount || 0) > Number(preCount || 0))
  );
  const cleanRejection =
    denied && !cur?.generating && !submissionUnknown && noModelReply && (!hadActivity || explicitRetryableDenial);
  return {
    denied,
    hasAuthHttpError,
    noModelReply,
    cleanRejection,
    reason: denied ? 'permission_denied' : 'generation_failed',
    submission_state: cleanRejection ? 'rejected' : 'unknown',
  };
}

function classifyAistudioQuotaFailure({
  cur,
  preCount,
  currentQuota,
  netFailuresSlice = [],
  sawActivity = false,
  sawModelOutput = false,
  submissionUnknown = false,
}) {
  const quotaText = String(currentQuota || '');
  const hasQuotaHttpError = (netFailuresSlice || []).some(
    (f) =>
      f?.status === 429 &&
      /(?:generateaccesstoken|streamgeneratecontent|generatecontent)/i.test(String(f?.url || ''))
  );
  const noModelReply = !sawModelOutput && !hasRealModelTurnOutput(cur, preCount, quotaText);
  const explicitQuotaRejection =
    /(?:failed\s+to\s+generate\s+content|quota\s*exceeded|daily\s*limit|rate\s*limit|resource\s*exhausted|too\s*many\s*requests|reached\s*(?:your|the)\s*limit|exceeded\s*your\s*current\s*quota|超出配额|额度已用完|今日额度|请求过于频繁|已达到(?:此模型的)?(?:每日|速率)?(?:请求)?上限|每日限额)/i.test(
      quotaText
    ) || hasQuotaHttpError;
  const hadActivity = Boolean(
    sawActivity || (cur && Number(cur.modelTurnCount || 0) > Number(preCount || 0))
  );
  const cleanRejection =
    Boolean(quotaText || hasQuotaHttpError) &&
    !cur?.generating &&
    !submissionUnknown &&
    noModelReply &&
    (!hadActivity || explicitQuotaRejection);
  return {
    hasQuotaHttpError,
    noModelReply,
    cleanRejection,
    submission_state: cleanRejection ? 'rejected' : 'unknown',
  };
}

async function runAiStudioWebInHeadless({
  promptText,
  attachments = [],
  accountId = 'acct-1',
  model = 'Pro',
  thinking = 'high',
  timeoutMs = 180000,
  keepSession = false,
}) {
  if (!ACCOUNT_ID_RE.test(accountId)) {
    throw new Error(`无效的账号 ID: ${accountId}`);
  }
  // 这个号还留着上一个追问对话：同一个浏览器只有一个页面，不能同时开第二个对话
  if (accountHasKeptSession(accountId)) {
    return { ok: false, reason: 'account_busy', error: `账号 ${accountId} 正在进行另一个追问对话` };
  }
  let keptSession = false;
  const cleanPrompt = String(promptText || '').trim();
  if (!cleanPrompt) {
    return { ok: false, reason: 'empty_prompt', error: 'AI Studio 网页端提示词不能为空' };
  }
  const targetModel = String(model || 'Pro').trim().slice(0, 48) || 'Pro';
  const targetThinking = String(thinking || 'high').trim().toLowerCase() || 'high';
  const checked = validateAttachmentList(attachments);
  if (!checked.ok) return checked;
  const safeFiles = checked.files;

  const clampedTimeout = Math.max(15000, Math.min(Number(timeoutMs) || 180000, 1200000));
  const totalDeadline = Date.now() + clampedTimeout;
  const isTimedOut = () => Date.now() >= totalDeadline;

  const inspectExpr = buildAiStudioInspectExpr();

  const runAttempt = async (forceSync) => {
    let entry;
    try {
      entry = await ensureWatcherBrowser(accountId, forceSync);
    } catch (err) {
      if (err && err.code === 'LOGIN_IN_PROGRESS') {
        return { ok: false, needs_human: true, reason: 'login_in_progress', error: err.message, failure_stage: 'authentication', submission_state: 'not_sent' };
      }
      return { ok: false, reason: 'worker_unavailable', error: 'AI Studio 浏览器启动失败', failure_stage: 'browser_connect', submission_state: 'not_sent' };
    }
    let cdp;
    try {
      const target = await waitForTarget(entry.port, 8000);
      cdp = new CdpClient(target.webSocketDebuggerUrl);
      await cdp.connect();
      await applyHumanUserAgent(cdp);
    } catch {
      if (cdp) cdp.close();
      return { ok: false, reason: 'ui_not_ready', error: 'AI Studio 浏览器连接或页面目标未就绪', failure_stage: 'browser_connect', submission_state: 'not_sent' };
    }
    let failureStage = 'navigation';
    let enteredTurn = false;
    try {
      await cdp.send('Page.enable');
      await cdp.send('Runtime.enable');
      await cdp.send('DOM.enable');
      await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true }).catch(() => {});
      await cdp.send('Page.bringToFront').catch(() => {});
      if (safeFiles.length > 0) {
        await cdp.send('Page.setInterceptFileChooserDialog', { enabled: true }, 5000).catch(() => {});
      }
      // 记录失败的网络请求，「权限遭拒」时一并带回，便于判断是哪一步被拒
      const netFailures = [];
      cdp.onEvent((method, params) => {
        if (method === 'Network.responseReceived') {
          const st = params.response?.status || 0;
          const url = String(params.response?.url || '');
          if (st >= 400 && !/\.(?:png|jpg|svg|woff2?|css)(?:\?|$)/i.test(url)) {
            if (netFailures.length < 200) {
              netFailures.push({ status: st, url: url.replace(/[?#].*$/, '').slice(0, 160), requestId: params.requestId });
            }
          }
        }
      });
      await cdp.send('Network.enable').catch(() => {});
      let navStartedAt = Date.now();
      let navigated = false;
      for (let attempt = 0; attempt < 2 && Date.now() + 3000 < totalDeadline; attempt++) {
        try {
          navStartedAt = Date.now();
          await cdp.send('Page.navigate', { url: 'https://aistudio.google.com/prompts/new_chat' },
            Math.min(20000, Math.max(1000, totalDeadline - Date.now())));
          navigated = true;
          break;
        } catch {
          if (attempt === 0 && Date.now() + 5000 < totalDeadline) await sleep(1200);
        }
      }
      if (!navigated) {
        return { ok: false, reason: 'ui_not_ready', error: 'AI Studio 页面导航未成功（尚未发送）',
          failure_stage: 'navigation', submission_state: 'not_sent' };
      }
      failureStage = 'composer';

      let state = null;
      const loadDeadline = Math.min(totalDeadline, Date.now() + 40000);
      // 刚启动的无头浏览器会先经 accounts.google.com 被动续登再跳回，瞬间看到登录页不算未登录：
      // 登录页要连续停留 8 秒（或到加载时限）才判定登录态失效
      let loginSince = 0;
      while (Date.now() < loadDeadline) {
        await sleep(700);
        try {
          state = await cdp.evalJs(inspectExpr);
        } catch {
          continue;
        }
        if (!state) continue;
        if (state.isLogin && !state.composerFound) {
          if (!loginSince) loginSince = Date.now();
          if (Date.now() - loginSince < 8000 && Date.now() + 700 < loadDeadline) continue;
          return {
            ok: false,
            needs_human: true,
            reason: 'auth_required', failure_stage: 'authentication', submission_state: 'not_sent',
            error: `账号 ${accountId} 在 aistudio.google.com 未登录或登录态已失效`,
          };
        }
        loginSince = 0;
        if (state.quotaHit) {
          return { ok: false, reason: 'quota_exceeded', failure_stage: 'quota', submission_state: 'rejected', error: `AI Studio 网页端配额受限：${state.quotaHit}` };
        }
        if (state.composerFound) break;
      }
      // 页面偶尔一直转圈（取访问令牌失败时整页起不来）：重新打开一次再等，还不行才报 ui_not_ready 换号
      let reopened = false;
      if ((!state || !state.composerFound) && !state?.isLogin && Date.now() + 30000 < totalDeadline) {
        reopened = true;
        try {
          navStartedAt = Date.now();
          await cdp.send('Page.navigate', { url: 'https://aistudio.google.com/prompts/new_chat' }, 20000);
          const retryDeadline = Math.min(totalDeadline, Date.now() + 30000);
          while (Date.now() < retryDeadline) {
            await sleep(700);
            try {
              state = await cdp.evalJs(inspectExpr);
            } catch {
              continue;
            }
            if (state?.quotaHit) {
              return { ok: false, reason: 'quota_exceeded', failure_stage: 'quota', submission_state: 'rejected', error: `AI Studio 网页端配额受限：${state.quotaHit}` };
            }
            if (state?.composerFound) break;
          }
        } catch {}
        if (state?.isLogin && !state.composerFound) {
          return {
            ok: false,
            needs_human: true,
            reason: 'auth_required', failure_stage: 'authentication', submission_state: 'not_sent',
            error: `账号 ${accountId} 在 aistudio.google.com 未登录或登录态已失效`,
          };
        }
      }
      if (isTimedOut()) {
        return { ok: false, reason: 'timeout', failure_stage: 'composer', submission_state: 'not_sent', error: '等待 AI Studio 网页端就绪超时' };
      }
      if (!state || !state.composerFound) {
        const evidence = await captureAistudioEvidence(cdp, accountId, netFailures);
        return { ok: false, reason: 'ui_not_ready', failure_stage: 'composer', submission_state: 'not_sent', error: `未在 aistudio.google.com 找到输入框${reopened ? '（已重开一次页面）' : ''}${evidence}` };
      }

      // 0. 输入框出现不等于页面就绪：模型列表、运行设置还在加载时就发送，AI Studio 会回「权限遭拒」。
      //    像人一样等：导航后至少 10 秒，且右侧模型名已加载、页面不再有加载圈，再选模型、打字、发送
      failureStage = 'page_settle';
      if (!(await waitForAistudioSettled(cdp, navStartedAt, Math.min(totalDeadline, Date.now() + 30000)))) {
        return { ok: false, reason: 'ui_not_ready', error: 'AI Studio 页面设置仍在加载（尚未发送）',
          failure_stage: 'page_settle', submission_state: 'not_sent' };
      }
      failureStage = 'model_settings';

      // 1. Best-effort select target model in AI Studio right-side settings panel
      // 只认目标模型名本身，避免按代际前缀误匹配同代默认模型
      const lowModel = targetModel.toLowerCase();
      const normalizedModel = lowModel.replace(/-/g, ' ');
      const modelParts = normalizedModel.split(/\s+/).filter(Boolean);
      const genericTierWords = new Set(['gemini', 'pro', 'flash', 'ultra', 'preview', 'exp', 'latest', 'thinking', 'fast']);
      const tokenList = [lowModel, normalizedModel];
      if (modelParts.length >= 3 && modelParts[0] === 'gemini' && /^\d+(?:\.\d+)?$/.test(modelParts[1])) {
        const suffix = modelParts.slice(2).join(' ');
        if (suffix && !genericTierWords.has(suffix)) tokenList.push(suffix);
      }
      const modelMatchTokens = Array.from(new Set(tokenList));
      const modelRes = await cdp
        .evalJs(`(() => {
          const tokens = ${JSON.stringify(modelMatchTokens)};
          const matches = (t) => {
            const low = String(t || '').toLowerCase();
            return tokens.some((tok) => low.includes(tok));
          };
          const sels = [
            'ms-model-selector button',
            'ms-model-selector-v3 button',
            '[data-test-id*="model-selector" i] button',
            'button.model-selector-card',
            'aside button[aria-haspopup]',
          ];
          let picker = null;
          for (const sel of sels) {
            for (const btn of document.querySelectorAll(sel)) {
              const r = btn.getBoundingClientRect();
              if (r.width > 0 && r.height > 0 && !btn.disabled) {
                picker = btn;
                break;
              }
            }
            if (picker) break;
          }
          if (!picker) return { status: 'no_picker' };
          const cur = (picker.innerText || picker.textContent || picker.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
          if (matches(cur)) return { status: 'already_selected', label: cur };
          picker.click();
          return { status: 'opened', label: cur };
        })()`)
        .catch(() => ({ status: 'eval_error' }));

      if (modelRes && modelRes.status === 'opened') {
        const pickDeadline = Date.now() + 2500;
        let modelPicked = false;
        while (Date.now() < pickDeadline) {
          await sleep(150);
          modelPicked = await cdp
            .evalJs(`(() => {
              const tokens = ${JSON.stringify(modelMatchTokens)};
              const upgradeRe = /(?:upgrade|subscribe|billing|api\\s*key|升级|订阅)/i;
              const matches = (t) => {
                const low = String(t || '').toLowerCase();
                return tokens.some((tok) => low.includes(tok));
              };
              const sels = [
                '.cdk-overlay-container [role="option"]',
                '.cdk-overlay-container [role="menuitem"]',
                '.cdk-overlay-container button',
                'ms-model-carousel-row',
                'mat-dialog-container button',
              ];
              for (const sel of sels) {
                for (const el of document.querySelectorAll(sel)) {
                  const r = el.getBoundingClientRect();
                  if (r.width <= 0 || r.height <= 0 || el.disabled) continue;
                  const txt = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                  if (!txt || !matches(txt) || upgradeRe.test(txt)) continue;
                  el.click();
                  return true;
                }
              }
              return false;
            })()`)
            .catch(() => false);
          if (modelPicked) break;
        }
        if (!modelPicked) {
          await cdp
            .send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
            .catch(() => {});
          await cdp
            .send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
            .catch(() => {});
        }
        await sleep(300);
      }

      // 1b. 核对模型真的换成了目标模型；没换上就不发（这个号可能今天没有这个模型），交给换号
      // 刚点过的模型名可能还没换上，最多等 2.5 秒
      let modelNow = '';
      for (let i = 0; i < 10; i += 1) {
        modelNow = await readAistudioModelLabel(cdp);
        if (modelNow && modelMatchTokens.some((tok) => modelNow.toLowerCase().includes(tok))) break;
        await sleep(250);
      }
      if (!modelNow || !modelMatchTokens.some((tok) => modelNow.toLowerCase().includes(tok))) {
        const evidence = await captureAistudioEvidence(cdp, accountId, netFailures);
        return {
          ok: false,
          reason: 'model_not_set', failure_stage: 'model_settings', submission_state: 'not_sent',
          error: `AI Studio 网页端没能把模型换成「${targetModel}」，已停止发送（看到：${JSON.stringify(modelNow).slice(0, 200)}）${evidence}`,
        };
      }

      // 2. Best-effort select thinking level (e.g. High) in AI Studio settings panel
      const thinkingLabels =
        targetThinking === 'low'
          ? ['low', '低']
          : targetThinking === 'medium'
            ? ['medium', '中']
            : targetThinking === 'xhigh'
              ? ['xhigh', 'max', '极高']
              : ['high', '高'];
      const thinkOpened = await cdp
        .evalJs(`(() => {
          const labels = ${JSON.stringify(thinkingLabels)};
          const isMatch = (t) => {
            const low = String(t || '').toLowerCase().replace(/\\s+/g, ' ').trim();
            return labels.some((l) => {
              if (low === l) return true;
              if (/^[a-z0-9]+$/i.test(l)) {
                return new RegExp('(?:^|[^a-z0-9])' + l + '(?:$|[^a-z0-9])', 'i').test(low);
              }
              return false;
            });
          };
          const sels = [
            'ms-thinking-level mat-select',
            '[data-test-id*="thinking" i] mat-select',
            'mat-select[aria-label*="Thinking" i]',
            'mat-select[aria-label*="思考"]',
          ];
          for (const sel of sels) {
            for (const el of document.querySelectorAll(sel)) {
              const r = el.getBoundingClientRect();
              if (r.width <= 0 || r.height <= 0) continue;
              const txt = (el.innerText || el.textContent || '').trim();
              if (isMatch(txt)) return 'already_set';
              el.click();
              return 'opened';
            }
          }
          return 'not_found';
        })()`)
        .catch(() => 'not_found');

      if (thinkOpened === 'opened') {
        await sleep(250);
        const thinkPicked = await cdp
          .evalJs(`(() => {
            const labels = ${JSON.stringify(thinkingLabels)};
            const isMatch = (t) => {
              const low = String(t || '').toLowerCase().replace(/\\s+/g, ' ').trim();
              return labels.some((l) => {
                if (low === l) return true;
                if (/^[a-z0-9]+$/i.test(l)) {
                  return new RegExp('(?:^|[^a-z0-9])' + l + '(?:$|[^a-z0-9])', 'i').test(low);
                }
                return false;
              });
            };
            for (const opt of document.querySelectorAll('.cdk-overlay-container [role="option"], mat-option')) {
              const r = opt.getBoundingClientRect();
              if (r.width <= 0 || r.height <= 0) continue;
              const txt = (opt.innerText || opt.textContent || '').trim();
              if (isMatch(txt)) {
                opt.click();
                return true;
              }
            }
            return false;
          })()`)
          .catch(() => false);
        if (!thinkPicked) {
          await cdp
            .send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
            .catch(() => {});
          await cdp
            .send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 })
            .catch(() => {});
        }
        await sleep(250);
      }

      // 2b. 核对思考档位真的是目标档；核对不上就不发，并把页面上和思考有关的控件留证
      const thinkingNow = await cdp
        .evalJs(`(() => {
          const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
          const sels = ['ms-thinking-level mat-select', '[data-test-id*="thinking" i] mat-select',
            'mat-select[aria-label*="Thinking" i]', 'mat-select[aria-label*="思考"]'];
          for (const sel of sels) {
            const el = Array.from(document.querySelectorAll(sel)).find(vis);
            if (el) return { found: true, text: (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim() };
          }
          const dump = Array.from(document.querySelectorAll('body *'))
            .filter((el) => vis(el) && el.children.length === 0 && /thinking|思考/i.test(el.textContent || ''))
            .slice(0, 8)
            .map((el) => {
              const chain = [];
              let n = el;
              for (let i = 0; i < 6 && n; i += 1) {
                chain.push(n.tagName + (n.getAttribute && n.getAttribute('aria-label') ? '[' + n.getAttribute('aria-label') + ']' : ''));
                n = n.parentElement;
              }
              return (el.textContent || '').trim().slice(0, 30) + ' <' + chain.join('<');
            });
          return { found: false, dump };
        })()`)
        .catch(() => ({ found: false, dump: [] }));
      const thinkingOk =
        thinkingNow && thinkingNow.found && thinkingLabels.some((l) => new RegExp(`(?:^|[^a-z0-9])${l}(?:$|[^a-z0-9])`, 'i').test(thinkingNow.text) || thinkingNow.text === l);
      if (!thinkingOk) {
        const evidence = await captureAistudioEvidence(cdp, accountId, netFailures);
        return {
          ok: false,
          reason: 'thinking_not_set', failure_stage: 'model_settings', submission_state: 'not_sent',
          error: `AI Studio 网页端没能核对思考档位为「${targetThinking}」，已停止发送（看到：${JSON.stringify(thinkingNow).slice(0, 600)}）${evidence}`,
        };
      }

      // 2c. 运行设置里的工具开关：「用 Google 搜索」默认开着，模型半路去搜索时免费号会整单报「权限遭拒」，一律关掉；
      //     复审要核算时用得上代码执行，默认打开；网址读取用不上，关掉。环境变量可改
      const toggles = await applyAistudioToolToggles(cdp);
      noteAistudioRun(accountId, modelNow, toggles.result);
      if (toggles.groundingStillOn) {
        const evidence = await captureAistudioEvidence(cdp, accountId, netFailures);
        return {
          ok: false,
          reason: 'tools_not_set', failure_stage: 'model_settings', submission_state: 'not_sent',
          error: `AI Studio 网页端没能关掉「用 Google 搜索」，已停止发送（看到：${JSON.stringify(toggles.result).slice(0, 400)}）${evidence}`,
        };
      }

      // 3. Optional native CDP file attachments
      failureStage = 'attachments';
      let attachedCount = 0;
      if (safeFiles.length > 0) {
        const att = await attachAistudioFiles(cdp, safeFiles);
        if (!att.ok) return { ...att, failure_stage: 'attachments', submission_state: 'not_sent' };
        attachedCount = att.count;
      }

      // 选完模型与思考档位后页面会重算运行设置，稍等再打字
      await sleep(1500);

      enteredTurn = true;
      const turnRes = await sendAistudioTurn({
        cdp,
        cleanPrompt,
        totalDeadline,
        clampedTimeout,
        inspectExpr,
        netFailures,
        accountId,
        targetModel,
        targetThinking,
        attachedCount,
      });
      const resumablePartial = Boolean(
        !turnRes.ok &&
        keepSession &&
        turnRes.can_resume_session &&
        turnRes.partial_reply &&
        ['timeout', 'generation_internal_error', 'generation_service_unavailable'].includes(turnRes.reason)
      );
      if ((turnRes.ok || resumablePartial) && keepSession) {
        // 留住这个对话页，委派方可以接着追问（要文件、要搜索结果）或在中断后同会话续接，不必每轮重开对话
        const sessionId = `s-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
        aistudioSessions.set(sessionId, {
          cdp,
          accountId,
          inspectExpr,
          netFailures,
          targetModel,
          targetThinking,
          lastUsedAt: Date.now(),
        });
        activeAccounts.add(accountId);
        keptSession = true;
        return resumablePartial
          ? { ...turnRes, session_id: sessionId, keep_session: true, resumable: true }
          : { ...turnRes, session_id: sessionId };
      }
      return turnRes;
    } catch {
      return {ok: false, reason: 'worker_error', error: 'AI Studio 页面操作中断',
        failure_stage: enteredTurn ? 'generation' : failureStage,
        submission_state: enteredTurn ? 'unknown' : 'not_sent'};
    } finally {
      try {
        await cdp.send('Page.setInterceptFileChooserDialog', { enabled: false }, 2000);
      } catch {}
      if (!keptSession) {
        try {
          await cdp.send('Page.navigate', { url: 'about:blank' }, 4000);
        } catch {}
        cdp.close();
      }
    }
  };

  const first = await runAttempt(false);
  // 「权限遭拒」实测伴随取访问令牌 GenerateAccessToken 返回 401：常驻的无头浏览器开太久，登录凭证没续上。
  // 关掉这个号的无头浏览器重开一次（重开时会经 accounts.google.com 被动续登，不重注入 Cookie），
  // 在同一个号上重试一次，还不行再交给上层换号
  // 剩余时间不够重开浏览器（最多约 45 秒）再跑一轮时不重试，原样报权限遭拒让上层换号
  if (!first.ok && (first.submission_state === 'not_sent' || first.submission_state === 'rejected') &&
      ['permission_denied', 'ui_not_ready', 'composer_lost', 'worker_unavailable'].includes(first.reason) &&
      totalDeadline - Date.now() > 120000) {
    if (await restartAccountBrowser(accountId)) {
      let retry;
      try {
        retry = await runAttempt(false);
      } catch {
        return {ok:false, reason:'worker_error', error:'同账号恢复未确认提交状态', failure_stage:'transport', submission_state:'unknown'};
      }
      if (retry.ok) return { ...retry, retried_after: first.reason };
      // 重试撞上超时之类的过渡失败时，报回第一次的权限遭拒，上层才会算这个号用不上
      return { ...retry, retried_after: first.reason };
    }
  }
  // 只有真没登录才重新注入 Cookie；「权限遭拒」与 Cookie 无关，重注入反而会盖掉无头目录里正常的登录会话
  if (!first.ok && first.reason === 'auth_required' && syncExternalCookiesEnabled() && first.submission_state === 'not_sent' && !isTimedOut()) {
    try {
      return await runAttempt(true);
    } catch (syncErr) {
      return {
        ok: false,
        needs_human: true,
        reason: 'auth_required', failure_stage: 'authentication', submission_state: 'unknown',
        error: String(syncErr?.message || first.error || '无头浏览器未登录'),
      };
    }
  }
  return first;
}

function extractAistudioPartialReply(snap, preCount, extraNotice = '', maxBytes = 65536) {
  if (!snap || !hasRealModelTurnOutput(snap, preCount, extraNotice)) return '';
  const raw = String(
    snap.latestNonErrorTurnText !== undefined ? snap.latestNonErrorTurnText : (snap.latestTurnText || '')
  ).trim();
  if (!raw) return '';
  const buf = Buffer.from(raw, 'utf8');
  if (buf.length <= maxBytes) return raw;
  let end = maxBytes;
  while (end > 0 && (buf[end] & 0xc0) === 0x80) end--;
  return buf.subarray(0, end).toString('utf8');
}

/**
 * 在已就绪的 AI Studio 对话页里发一轮：写进输入框、点运行、等这一轮回答稳定。
 * 首轮和追问共用（追问时页面还是同一个对话，回合数从当前值往上数）。
 */
async function sendAistudioTurn({
  cdp,
  cleanPrompt,
  totalDeadline,
  clampedTimeout,
  inspectExpr,
  netFailures,
  accountId,
  targetModel,
  targetThinking,
  attachedCount = 0,
}) {
  const turnStartedAt = Date.now();
  const isTimedOut = () => Date.now() >= totalDeadline;
  const originalCdp = cdp;
  const remainingCall = (limit = 15000) => {
    const remaining = totalDeadline - Date.now();
    if (remaining <= 0) throw new Error('turn deadline reached');
    return Math.min(limit, remaining);
  };
  // Native CdpClient.send timers now cannot exceed the shared turn deadline,
  // including evidence, dialog and final read operations.
  const withinDeadline = async operation => {
    const value = await operation();
    if (isTimedOut()) throw new Error('turn deadline reached');
    return value;
  };
  cdp = {
    evalJs: async (expr, limit) => withinDeadline(() => originalCdp.evalJs(expr, remainingCall(limit))),
    send: async (method, params, limit) => withinDeadline(() => originalCdp.send(method, params, remainingCall(limit))),
  };
  // 只看这一轮里新出的失败请求：留着追问的对话里，前几轮的 401/403 不算这一轮的
  const netStart = netFailures.length;
  // 4. Focus composer and insert prompt via native CDP Input.insertText (triggers Angular change detection)
  const beforeTurn = await cdp.evalJs(inspectExpr).catch(() => null);
  if (!beforeTurn || !Number.isInteger(beforeTurn.modelTurnCount)) {
    return { ok: false, reason: 'ui_not_ready', error: '无法确认发送前的对话状态（尚未发送）',
      failure_stage: 'composer', submission_state: 'not_sent' };
  }
  const preCount = beforeTurn.modelTurnCount;
  const focusedComposer = await cdp
    .evalJs(`(() => {
      const sels = [
        'textarea[aria-label="Enter a prompt"]',
        'ms-autosize-textarea textarea',
        'textarea[aria-label*="Type something" i]',
        'textarea[aria-label*="prompt" i]',
        'textarea[placeholder*="Type something" i]',
        'textarea[placeholder*="Start typing" i]',
        'main textarea',
        'footer textarea',
        'ms-prompt-input-wrapper textarea',
        '[contenteditable="true"][role="textbox"]',
      ];
      for (const sel of sels) {
        for (const el of document.querySelectorAll(sel)) {
          const r = el.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0 || el.closest('mat-dialog-container, [role="dialog"]')) continue;
          el.focus();
          el.click();
          if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
            if (typeof el.select === 'function') el.select();
          }
          return true;
        }
      }
      return false;
    })()`)
    .catch(() => false);

  if (!focusedComposer) {
    return { ok: false, reason: 'composer_lost', error: 'AI Studio 输入框定位失败', failure_stage: 'composer', submission_state: 'not_sent' };
  }
  await sleep(150);
  // 长提示词（代码复审常见几百 KB）逐字 insertText 会超时：先用原生 value 写入整段并发 input 事件，
  // 再补插一个空格让 Angular 走真实输入链路；写不进去才退回 insertText，并按长度放宽超时
  let filledByValue = false;
  let fillDiag = '';
  if (cleanPrompt.length > 8000) {
    filledByValue = await cdp
      .evalJs(
        `(() => {
          let el = document.activeElement;
          if (!el || (el.tagName !== 'TEXTAREA' && el.tagName !== 'INPUT')) {
            el = Array.from(document.querySelectorAll('ms-prompt-input-wrapper textarea, ms-autosize-textarea textarea, textarea'))
              .find((t) => { const r = t.getBoundingClientRect(); return r.width > 0 && r.height > 0 && !t.closest('mat-dialog-container, [role="dialog"]'); });
            if (!el) return 'no-textarea:' + (document.activeElement && document.activeElement.tagName);
            el.focus();
          }
          const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
          Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, ${JSON.stringify(cleanPrompt.slice(0, -1))});
          el.dispatchEvent(new Event('input', { bubbles: true }));
          el.setSelectionRange(el.value.length, el.value.length);
          return el.value.length;
        })()`,
        30000
      )
      .then((len) => {
        fillDiag = `fill=${len}/${cleanPrompt.length}`;
        return Number(len) >= Math.floor((cleanPrompt.length - 1) * 0.98);
      })
      .catch((err) => {
        fillDiag = `fill-error=${String(err?.message || err).slice(0, 120)}`;
        return false;
      });
    if (filledByValue) {
      // 整段写入后页面要重排、数词元，渲染进程可能忙十几秒：末字符补插失败不算失败，改用 value 补上
      const typed = await cdp
        .send('Input.insertText', { text: cleanPrompt.slice(-1) }, 45000)
        .then(() => true)
        .catch(() => false);
      if (!typed) {
        await cdp
          .evalJs(
            `(() => {
              const el = document.activeElement && document.activeElement.tagName === 'TEXTAREA'
                ? document.activeElement
                : document.querySelector('ms-prompt-input-wrapper textarea, ms-autosize-textarea textarea, textarea');
              if (!el) return false;
              Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(el, el.value + ${JSON.stringify(cleanPrompt.slice(-1))});
              el.dispatchEvent(new Event('input', { bubbles: true }));
              return true;
            })()`,
            45000
          )
          .catch(() => false);
      }
    }
  }
  if (!filledByValue) {
    const insertTimeout = Math.min(180000, 25000 + Math.ceil(cleanPrompt.length / 2000) * 1000);
    try {
      await cdp.send('Input.insertText', { text: cleanPrompt }, insertTimeout);
    } catch (err) {
      return {ok:false, reason:'composer_lost', error:'AI Studio 输入内容未确认（尚未发送）', failure_stage:'input', submission_state:'not_sent'};
    }
  }
  // 长提示词写进去后页面要数词元，等它算完再点运行
  await sleep(cleanPrompt.length > 8000 ? 4000 : 1200);

  const composerProbe = `(() => {
    const sels = ['textarea[aria-label="Enter a prompt"]','ms-autosize-textarea textarea',
      'textarea[aria-label*="prompt" i]','textarea[aria-label*="Type something" i]',
      'textarea[placeholder*="Type something" i]','textarea[placeholder*="Start typing" i]',
      'ms-prompt-input-wrapper textarea','main textarea','footer textarea','[contenteditable="true"][role="textbox"]'];
    const matches = el => !!el && sels.some(sel => el.matches(sel)) &&
      el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0 &&
      !el.closest('mat-dialog-container,[role="dialog"]');
    const active = document.activeElement;
    const candidates = [...new Set(sels.flatMap(sel => Array.from(document.querySelectorAll(sel))))].filter(matches);
    const el = matches(active) ? active : candidates.length === 1 ? candidates[0] : null;
    if (!el) return false;
    const value = el.tagName === 'TEXTAREA' || el.tagName === 'INPUT' ? el.value : el.innerText;
    return value === ${JSON.stringify(cleanPrompt)};
  })()`;
  const checkComposer = () => Date.now() >= totalDeadline ? Promise.resolve(false) :
    cdp.evalJs(composerProbe, Math.min(15000, Math.max(1,totalDeadline-Date.now()))).catch(() => false);
  if (!(await checkComposer())) {
    // The first fill may have partly succeeded (including the last character).
    // Replace the whole value once, never append another guessed suffix.
    const repaired = await cdp.evalJs(`(() => {
      const el = document.activeElement;
      if (!el || el.closest('mat-dialog-container,[role="dialog"]') || el.getBoundingClientRect().width <= 0 ||
          el.getBoundingClientRect().height <= 0 || !(el.tagName === 'TEXTAREA' || el.matches('[contenteditable="true"][role="textbox"]'))) return false;
      if (el.tagName === 'TEXTAREA') {
        Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(el, ${JSON.stringify(cleanPrompt)});
      } else {
        el.textContent = ${JSON.stringify(cleanPrompt)};
      }
      el.dispatchEvent(new Event('input',{bubbles:true}));
      return true;
    })()`).catch(() => false);
    if (repaired) await sleep(1200);
    if (!repaired || !(await checkComposer())) {
      return {ok:false, reason:'composer_lost', error:'输入内容与完整请求不一致，已停止发送',
        failure_stage:'input', submission_state:'not_sent'};
    }
  }

  if (Date.now() >= totalDeadline) return {ok:false,reason:"timeout",error:"发送前总时限已到",failure_stage:"input",submission_state:"not_sent"};

  // 5. Click Run button (poll briefly for Angular to enable it, then Cmd+Enter fallback)
  let clickedRun = false;
  let submissionUnknown = false;
  const runBtnDeadline = Math.min(totalDeadline, Date.now() + (cleanPrompt.length > 8000 ? 15000 : 5000));
  while (Date.now() < runBtnDeadline) {
    clickedRun = await cdp
      .evalJs(`(() => {
        if (!(${composerProbe})) return 'input_changed';
        const sels = [
          'run-button button',
          'button.run-button',
          'button[aria-label="Run"]',
          'button[aria-label="Run prompt"]',
          'button[aria-label="运行"]',
        ];
        for (const sel of sels) {
          for (const btn of document.querySelectorAll(sel)) {
            const r = btn.getBoundingClientRect();
            if (r.width > 0 && r.height > 0 && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true') {
              btn.click();
              return true;
            }
          }
        }
        for (const btn of document.querySelectorAll('button')) {
          const r = btn.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0 || btn.disabled || btn.getAttribute('aria-disabled') === 'true') continue;
          const aria = (btn.getAttribute('aria-label') || '').toLowerCase();
          if (aria.includes('close') || aria.includes('settings') || aria.includes('panel')) continue;
          const txt = (btn.innerText || btn.textContent || '').trim();
          if (/^Run\\b/i.test(txt) || /^运行/.test(txt)) {
            btn.click();
            return true;
          }
        }
        return false;
      })()`, Math.min(15000, Math.max(1,totalDeadline-Date.now())))
      .catch(() => { submissionUnknown = true; return false; });
    if (clickedRun === "input_changed") return {ok:false, reason:"composer_lost", error:"点击前输入内容变动，已停止发送", failure_stage:"input", submission_state:"not_sent"};
    if (clickedRun || submissionUnknown) break;
    await sleep(250);
  }

  if (!clickedRun && !submissionUnknown) {
    if (Date.now() >= totalDeadline) return {ok:false,reason:"timeout",error:"总时限已到，尚未发送",failure_stage:"submission",submission_state:"not_sent"};
    if (!(await checkComposer())) return {ok:false,reason:"composer_lost", error:"发送前输入内容未确认",failure_stage:"input",submission_state:"not_sent"};
    if (Date.now() >= totalDeadline) return {ok:false,reason:"timeout",error:"总时限已到，尚未发送",failure_stage:"submission",submission_state:"not_sent"};
    try {
    await cdp.send('Input.dispatchKeyEvent', {
      type: 'keyDown',
      key: 'Enter',
      code: 'Enter',
      modifiers: 4, // Meta / Cmd on macOS
      windowsVirtualKeyCode: 13,
    });
    await cdp.send('Input.dispatchKeyEvent', {
      type: 'keyUp',
      key: 'Enter',
      code: 'Enter',
      modifiers: 4,
      windowsVirtualKeyCode: 13,
    });
    } catch { submissionUnknown = true; }
  }

  // 6. Wait for generation to start and finish cleanly
  let sawActivity = false;
  let sawModelOutput = false;
  let lastText = '';
  let stableTicks = 0;
  let lastCur = null;
  let bannerCleared = beforeTurn.generationError?.scope !== 'banner';
  // Keep quota/permission and generic generation failures scoped exactly
  // like the dedicated generation error. Old identical global notifications
  // do not become current just because a new model reply appeared.
  const bannerSignal = (snap, kind) => String(snap['banner' + kind + 'Hit']
    ?? (kind === 'Perm' ? snap.permHit : snap.quotaHit) ?? '');
  const turnSignal = (snap, kind) => String(snap['turn' + kind + 'Hit'] || '');
  const beforeBanner = {Perm: bannerSignal(beforeTurn,'Perm'), Quota: bannerSignal(beforeTurn,'Quota')};
  const beforeInline = {Perm: turnSignal(beforeTurn,'Perm'), Quota: turnSignal(beforeTurn,'Quota')};
  const cleared = {Perm: !beforeBanner.Perm, Quota: !beforeBanner.Quota};
  const readSignal = (snapshot, kind) => {
    const banner = bannerSignal(snapshot, kind);
    const inline = turnSignal(snapshot, kind);
    if (!banner) cleared[kind] = true;
    const freshBanner = banner && (banner !== beforeBanner[kind] || cleared[kind]) ? banner : '';
    const freshInline = inline && (inline !== beforeInline[kind] || snapshot.modelTurnCount > preCount) ? inline : '';
    return { primary: freshInline || freshBanner, banner: freshBanner, inline: freshInline };
  };
  // Toast/card errors can render 1-2 frames before Angular flips Stop back to Run; wait briefly for generating to settle.
  const settleGeneratingBeforeErrorReturn = async (initialCur, initialNotice = '') => {
    const settled = await settleAistudioGeneratingBeforeError({
      initialCur,
      initialNotice,
      preCount,
      totalDeadline,
      inspect: (timeoutMs) => cdp.evalJs(inspectExpr, timeoutMs),
      sawActivity,
      sawModelOutput,
    });
    lastCur = settled.snap;
    sawActivity = settled.sawActivity;
    sawModelOutput = settled.sawModelOutput;
    return settled.snap;
  };
  const startGraceDeadline = Math.min(totalDeadline, Date.now() + 25000);
  while (!isTimedOut()) {
    await sleep(900);
    let cur = null;
    try {
      cur = await cdp.evalJs(inspectExpr);
    } catch {
      stableTicks = 0;
      lastText = '';
      continue;
    }
    if (!cur) {
      stableTicks = 0;
      lastText = '';
      continue;
    }
    lastCur = cur;
    // AI Studio 首次保存对话时弹「存到 Google Drive」：选不存盘的「临时对话」，不开 Drive，也不挡住结果
    await cdp
      .evalJs(`(() => {
        for (const d of document.querySelectorAll('mat-dialog-container, [role="dialog"]')) {
          const txt = d.innerText || '';
          if (!/Google Drive|云端硬盘/i.test(txt)) continue;
          const btn = Array.from(d.querySelectorAll('button')).find((b) => /Temporary chat|临时/i.test(b.innerText || ''));
          if (btn) { btn.click(); return true; }
        }
        return false;
      })()`)
      .catch(() => false);
    if (cur.isLogin) {
      return { ok: false, needs_human: true, reason: 'auth_required', failure_stage: 'authentication', submission_state: 'unknown', error: 'AI Studio 登录态在执行期间失效' };
    }
    // 上传条款框晚弹出来时也立刻停：它挡着发送，框里的「Generating」示意图还会被误认成正在生成
    const mediaStatus = await handleMediaTermsDialog(cdp);
    if (isTimedOut()) break;
    if (mediaStatus === 'blocked') return { ...MEDIA_TERMS_FAILURE, failure_stage: 'attachments', submission_state: 'unknown' };
    const quotaSig = readSignal(cur, 'Quota');
    const permSig = readSignal(cur, 'Perm');
    const currentQuota = quotaSig.primary;
    const currentPerm = permSig.primary;
    if (currentQuota) {
      cur = await settleGeneratingBeforeErrorReturn(cur, currentQuota);
      const settledQuota = readSignal(cur, 'Quota').primary || currentQuota;
      const classifiedQuota = classifyAistudioQuotaFailure({
        cur,
        preCount,
        currentQuota: settledQuota,
        netFailuresSlice: netFailures.slice(netStart),
        sawActivity,
        sawModelOutput,
        submissionUnknown,
      });
      const partial = extractAistudioPartialReply(cur, preCount, settledQuota);
      return { ok: false, reason: 'quota_exceeded', failure_stage: 'quota',
        failure_observed_after_ms: Math.max(0,Date.now()-turnStartedAt),
        submission_state: classifiedQuota.submission_state,
        ...(partial ? { partial_reply: partial, partial_reply_chars: partial.length } : {}),
        error: `AI Studio 网页端配额受限：${settledQuota}` };
    }
    if (currentPerm) {
      const observedAt = Math.max(0,Date.now()-turnStartedAt);
      cur = await settleGeneratingBeforeErrorReturn(cur, currentPerm);
      const settledPermSig = readSignal(cur, 'Perm');
      const finalPerm = settledPermSig.primary || currentPerm;
      const finalBannerPerm = settledPermSig.banner || permSig.banner;
      const evidence = await captureAistudioEvidence(cdp, accountId, netFailures);
      // 页面上的「Failed to generate content」不一定是权限问题：只有原文写明 permission denied
      // 或网络记录里有 401/403 才叫权限遭拒，其余如实报「生成失败」加页面原文
      const classified = classifyAistudioPermissionFailure({
        cur,
        preCount,
        currentPerm: finalPerm,
        currentBannerPerm: finalBannerPerm,
        netFailuresSlice: netFailures.slice(netStart),
        sawActivity,
        sawModelOutput,
        submissionUnknown,
      });
      const partial = extractAistudioPartialReply(cur, preCount, finalPerm);
      return {
        ok: false,
        reason: classified.reason,
        failure_stage: 'generation', failure_observed_after_ms: observedAt,
        submission_state: classified.submission_state,
        ...(partial ? { partial_reply: partial, partial_reply_chars: partial.length } : {}),
        error: classified.denied
          ? `AI Studio 账号 ${accountId} 权限遭拒：${finalPerm}${evidence}`
          : `AI Studio 账号 ${accountId} 生成失败（页面原文）：${finalPerm}${evidence}`,
      };
    }
    const pageError = cur.generationError;
    const beforeError = beforeTurn.generationError;
    if (!pageError || pageError.scope !== 'banner') bannerCleared = true;
    const changedError = !beforeError || beforeError.code !== pageError?.code || beforeError.scope !== pageError?.scope;
    const newGenerationError = pageError && ['internal_error','service_unavailable'].includes(pageError.code)
      && (pageError.scope === 'turn' ? (changedError || cur.modelTurnCount > preCount)
        : pageError.scope === 'banner' && (changedError || bannerCleared));
    if (newGenerationError) {
      // Same turn visibly failed. Preserve local screenshot best-effort, never
      // claim completion or ask the same/other account to repeat a sent turn.
      const observedAt = Math.max(0,Date.now()-turnStartedAt);
      const evidence = await captureAistudioEvidence(cdp, accountId, []);
      const partial = extractAistudioPartialReply(cur, preCount, String(pageError.text || ''));
      const canResume = Boolean(partial && !cur.generating);
      return {ok:false, reason:pageError.code === 'internal_error' ? 'generation_internal_error' : 'generation_service_unavailable',
        failure_stage:'generation', submission_state:'unknown', failure_observed_after_ms:observedAt,
        ...(partial ? { partial_reply: partial, partial_reply_chars: partial.length } : {}),
        ...(canResume ? { can_resume_session: true } : {}),
        error:pageError.code === 'internal_error' ? 'AI Studio returned an internal error.' + evidence : 'AI Studio service unavailable.' + evidence};
    }
    if (cur.generating || cur.modelTurnCount > preCount) {
      sawActivity = true;
    }
    if (hasRealModelTurnOutput(cur, preCount)) {
      sawModelOutput = true;
    }
    if (!sawActivity && Date.now() > startGraceDeadline) {
      // 带上截图与失败请求：没开始生成的原因多半就在页面上（弹框、没登录、按钮灰着）
      const evidence = await captureAistudioEvidence(cdp, accountId, netFailures);
      return {
        ok: false,
        reason: 'run_not_started', failure_stage: 'submission', submission_state: 'unknown',
        error: `AI Studio 网页端未检测到生成开始（可能未登录、配额受限或 UI 变更）${evidence}`,
      };
    }
    if (sawActivity && !cur.generating && (!cur.generationError || cur.generationError.scope === 'banner')
        && cur.modelTurnCount > preCount && cur.latestTurnText) {
      if (cur.latestTurnText === lastText) {
        stableTicks += 1;
        if (stableTicks >= 2) {
          if (isTimedOut()) break;
          // Post-response model verification: read the live model selector label after generation finishes
          // to detect silent upstream downgrades (e.g. Pro silently replaced with Flash).
          const observedModel = await readAistudioModelLabel(cdp).catch(() => '');
          const cleanObserved = String(observedModel || '').replace(/\s+/g, ' ').trim();
          let modelVerified = null;
          const lowTarget = String(targetModel || '').toLowerCase().trim();
          const normTarget = lowTarget.replace(/[\s-]+/g, ' ').trim();
          const lowObserved = cleanObserved.toLowerCase();
          if (cleanObserved && (/(?:^|[^a-z0-9])(?:gemini|flash|pro|ultra|2\.5|3\.0|3\.1|4\.0)(?:$|[^a-z0-9])/i.test(cleanObserved) || (normTarget && lowObserved.includes(normTarget)))) {
            const parts = normTarget.split(/\s+/).filter(Boolean);
            const genericWords = new Set(['gemini', 'pro', 'flash', 'ultra', 'preview', 'exp', 'latest', 'thinking', 'fast']);
            const tokens = [lowTarget, normTarget];
            if (parts.length >= 3 && parts[0] === 'gemini' && /^\d+(?:\.\d+)?$/.test(parts[1])) {
              const suffix = parts.slice(2).join(' ');
              if (suffix && !genericWords.has(suffix)) tokens.push(suffix);
            }
            modelVerified = tokens.filter(Boolean).some((tok) => lowObserved.includes(tok));
            if (modelVerified === false) {
              const evidence = await captureAistudioEvidence(cdp, accountId, netFailures);
              return {
                ok: false,
                reason: 'model_downgraded',
                failure_stage: 'generation',
                submission_state: 'confirmed',
                model: targetModel,
                observed_model: cleanObserved.slice(0, 120),
                thinking: targetThinking,
                error: `AI Studio 生成完成后检测到模型静默降级：期望「${targetModel}」，实际「${cleanObserved.slice(0, 120)}」${evidence}`,
              };
            }
          }
          return {
            ok: true,
            reason: 'completed', submission_state: 'confirmed',
            text: cur.latestTurnText,
            model: targetModel,
            ...(cleanObserved ? { observed_model: cleanObserved.slice(0, 120) } : {}),
            ...(modelVerified !== null ? { model_verified: modelVerified } : {}),
            thinking: targetThinking,
            attachedCount,
            url: cur.href,
          };
        }
      } else {
        lastText = cur.latestTurnText;
        stableTicks = 1;
      }
    } else {
      stableTicks = 0;
      lastText = '';
    }
  }

  // A single non-generating-looking read at the deadline is not a completed
  // turn. Only two stable, in-budget reads can produce success above.
  const evidence = await captureAistudioEvidence(cdp, accountId, netFailures);
  const partial = extractAistudioPartialReply(lastCur, preCount);
  const canResume = Boolean(partial && lastCur && !lastCur.generating);
  const where = lastCur
    ? `生成中=${Boolean(lastCur.generating)}，模型回合 ${lastCur.modelTurnCount}（发送前 ${preCount}），已出字 ${String(lastCur.latestTurnText || '').length}`
    : '页面无状态';
  return {
    ok: false,
    reason: 'timeout', failure_stage: 'generation', submission_state: 'unknown',
    ...(partial ? { partial_reply: partial, partial_reply_chars: partial.length } : {}),
    ...(canResume ? { can_resume_session: true } : {}),
    error: `AI Studio 网页端生成超时（>${Math.round(clampedTimeout / 1000)}s，${where}）${evidence}`,
  };
}

/**
 * Gemini 网页模型菜单里的「思考等级」子菜单选「高」，再重新打开菜单核对确实勾上了。
 * 菜单结构（2026-12 实测）：按钮 data-test-id=bard-mode-menu-button → gem-menu[data-test-id=gem-mode-menu]
 * → gem-menu-item[role=menuitem]「思考等级」→ 子菜单 gem-menu-item[role=menuitemradio]「低 / 中 / 高」，aria-checked 标当前项。
 */
async function ensureGeminiThinkingHigh(cdp) {
  const esc = async () => {
    await cdp.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 }).catch(() => {});
    await cdp.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 }).catch(() => {});
  };
  const visible = `const vis = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };`;
  const openMenu = `(() => { ${visible}
    const b = Array.from(document.querySelectorAll('[data-test-id="bard-mode-menu-button"]')).find(vis);
    if (!b) return false; b.click(); return true; })()`;
  const openThinking = `(() => { ${visible}
    const item = Array.from(document.querySelectorAll('[data-test-id="gem-mode-menu"] [role="menuitem"]')).find((el) => vis(el) && /思考等级|thinking level/i.test(el.innerText || ''));
    if (!item) return false; item.dispatchEvent(new MouseEvent('mouseenter', { bubbles: true })); item.click(); return true; })()`;
  const readLevels = `(() => { ${visible}
    return Array.from(document.querySelectorAll('[role="menuitemradio"]')).filter(vis)
      .map((el) => ({ first: ((el.innerText || '').split('\\n')[0] || '').trim(), checked: el.getAttribute('aria-checked') === 'true' }))
      .filter((x) => /^(低|中|高|low|medium|high)$/i.test(x.first)); })()`;
  const clickHigh = `(() => { ${visible}
    const el = Array.from(document.querySelectorAll('[role="menuitemradio"]')).find((x) => vis(x) && /^(高|high)$/i.test(((x.innerText || '').split('\\n')[0] || '').trim()));
    if (!el) return false; el.click(); return true; })()`;
  const isHigh = (levels) => Array.isArray(levels) && levels.some((l) => /^(高|high)$/i.test(l.first) && l.checked);

  for (let attempt = 0; attempt < 2; attempt += 1) {
    if (!(await cdp.evalJs(openMenu))) return { ok: false, state: 'no_model_button' };
    await sleep(1200);
    if (!(await cdp.evalJs(openThinking))) {
      await esc();
      return { ok: false, state: 'no_thinking_menu' };
    }
    await sleep(1200);
    const levels = await cdp.evalJs(readLevels);
    if (isHigh(levels)) {
      await esc();
      await sleep(300);
      await esc();
      return { ok: true, state: 'already_high' };
    }
    await cdp.evalJs(clickHigh);
    await sleep(1500);
    await esc();
    await sleep(300);
    await esc();
    await sleep(800);
  }
  // 两次都点了还核对不上
  if (await cdp.evalJs(openMenu)) {
    await sleep(1200);
    await cdp.evalJs(openThinking);
    await sleep(1200);
    const levels = await cdp.evalJs(readLevels);
    await esc();
    await sleep(300);
    await esc();
    if (isHigh(levels)) return { ok: true, state: 'set_high' };
    return { ok: false, state: `levels=${JSON.stringify(levels)}` };
  }
  return { ok: false, state: 'verify_failed' };
}

/** Gemini 网页「真正就绪」：导航后满 10 秒、模型切换按钮有名字、没有加载圈，连续两次检查都满足 */
async function waitForGeminiSettled(cdp, navStartedAt, deadline) {
  const probe = `(() => {
    const visible = (el) => {
      if (!el) return false;
      const r = el.getBoundingClientRect();
      if (!(r.width > 0 && r.height > 0)) return false;
      if (typeof getComputedStyle === 'function') {
        try {
          const st = getComputedStyle(el);
          if (st && (st.display === 'none' || st.visibility === 'hidden')) return false;
        } catch {}
      }
      return true;
    };
    const picker = Array.from(document.querySelectorAll(
      '[data-test-id="bard-mode-menu-button"], bard-mode-switcher button, [data-test-id*="mode-switcher" i] button, button.input-area-switch'
    )).find(visible);
    const label = picker ? (picker.innerText || picker.textContent || '').replace(/\\s+/g, ' ').trim() : '';
    const loading = Array.from(document.querySelectorAll('mat-progress-bar, mat-spinner, mat-progress-spinner'))
      .some((el) => visible(el) && !el.closest('model-response, user-query, bard-sidenav, side-navigation-v2, mat-sidenav, nav, aside'));
    const hasChrome = Array.from(document.querySelectorAll('bard-sidenav, side-navigation-v2, top-bar-actions, header'))
      .some(visible);
    return { label, loading, hasChrome };
  })()`;
  let readyTicks = 0;
  let skeletonTicks = 0;
  while (Date.now() < deadline) {
    const st = await cdp.evalJs(probe, Math.min(5000, Math.max(1,deadline-Date.now()))).catch(() => null);
    const ready = st && st.label && !st.loading;
    readyTicks = ready ? readyTicks + 1 : 0;
    if (readyTicks >= 2 && Date.now() - navStartedAt >= 10000) return true;
    const isSkeleton = Boolean(st && !st.label && !st.loading && st.hasChrome === false);
    skeletonTicks = isSkeleton && Date.now() - navStartedAt >= 10000 ? skeletonTicks + 1 : 0;
    if (skeletonTicks >= 2) return false;
    await sleep(800);
  }
  return false;
}

async function captureGeminiDebugScreenshot(cdp, prefix, accountId, timeoutMs = 8000) {
  try {
    const dir = path.join(os.homedir(), '.gemini-local-mcp', 'debug');
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    try { fs.chmodSync(dir, 0o700); } catch {}
    const capMs = Math.max(1500, Math.min(8000, Number(timeoutMs) || 8000));
    const shot = await cdp.send('Page.captureScreenshot', { format: 'png' }, capMs);
    const file = path.join(dir, `${prefix}${accountId}-${Date.now()}.png`);
    fs.writeFileSync(file, Buffer.from(shot.data, 'base64'), { mode: 0o600 });
    const re = new RegExp(`^${prefix.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}.*\\.png$`);
    const old = fs
      .readdirSync(dir)
      .filter((n) => re.test(n))
      .map((n) => {
        try { return { n, t: fs.statSync(path.join(dir, n)).mtimeMs }; } catch { return null; }
      })
      .filter(Boolean)
      .sort((a, b) => b.t - a.t)
      .slice(20);
    for (const { n } of old) fs.rmSync(path.join(dir, n), { force: true });
    return `；截图 ${file}`;
  } catch {
    return '';
  }
}

/**
 * 在旧文档打 epoch 标记后再硬刷新/重新导航 Gemini 首页，确保同 URL 导航完成前不会误读到旧 DOM 的 composerFound=true。
 */
async function reloadGeminiHomeAndWait({
  cdp,
  inspectHomeExpr,
  totalDeadline,
  waitBudgetMs = 22000,
  reserveMs = 12000,
  useNavigate = false,
  requireNewDoc = false,
  sleepFn = sleep,
}) {
  const token = `mcp-reload-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  const stamped = await cdp
    .evalJs(`(() => { globalThis.__mcpGeminiReloadToken = ${JSON.stringify(token)}; return true; })()`, 3000)
    .catch(() => false);
  await cdp.send('Page.bringToFront').catch(() => {});
  const navTimeout = Math.min(15000, Math.max(3000, totalDeadline - Date.now()));
  if (useNavigate) {
    await cdp.send('Page.navigate', { url: 'https://gemini.google.com/app' }, navTimeout).catch(() => {});
  } else {
    await cdp.send('Page.reload', { ignoreCache: true }, navTimeout).catch(() => {});
  }
  let reloadAt = Date.now();
  const waitDeadline = Math.min(totalDeadline - reserveMs, reloadAt + waitBudgetMs);
  const unloadGraceDeadline = Math.min(waitDeadline, reloadAt + 8000);
  const inspectWithEpoch = `(() => {
    const res = ${inspectHomeExpr};
    return res ? Object.assign({}, res, { __reloadCleared: globalThis.__mcpGeminiReloadToken !== ${JSON.stringify(token)} }) : null;
  })()`;
  let state = null;
  let sawNewDoc = !stamped;
  while (Date.now() < waitDeadline) {
    await sleepFn(700);
    if (Date.now() >= waitDeadline) break;
    const probe = await cdp
      .evalJs(inspectWithEpoch, Math.min(5000, Math.max(1000, waitDeadline - Date.now())))
      .catch(() => null);
    if (!probe) {
      // evalJs 失败可能是旧页短暂卡顿，不提前置 sawNewDoc；等新文档上下文出现后再由 __reloadCleared 确认
      continue;
    }
    if (!sawNewDoc && probe.__reloadCleared) {
      sawNewDoc = true;
      reloadAt = Date.now();
    }
    state = probe;
    if (state.isLogin) {
      return { ok: false, authRequired: true, reloadAt, state, sawNewDoc };
    }
    if (!sawNewDoc && (requireNewDoc || Date.now() < unloadGraceDeadline)) continue;
    if (state.composerFound) {
      return { ok: true, authRequired: false, reloadAt, state, sawNewDoc };
    }
  }
  return { ok: false, authRequired: false, reloadAt, state, sawNewDoc };
}

/** 权限遭拒时留证：截图存到 ~/.gemini-local-mcp/debug/，并带回失败请求的状态码与正文开头 */
async function captureAistudioEvidence(cdp, accountId, netFailures) {
  const parts = [];
  try {
    const dir = path.join(os.homedir(), '.gemini-local-mcp', 'debug');
    fs.mkdirSync(dir, { recursive: true });
    const shot = await cdp.send('Page.captureScreenshot', { format: 'png' }, 10000);
    const file = path.join(dir, `aistudio-${accountId}-${Date.now()}.png`);
    fs.writeFileSync(file, Buffer.from(shot.data, 'base64'), {mode:0o600});
    parts.push(`截图 ${file}`);
    // 取证截图只留最近 40 张，不让它们一直堆在用户主目录里
    const old = fs
      .readdirSync(dir)
      .filter((n) => /^aistudio-.*\.png$/.test(n))
      .map((n) => {
        try {
          return { n, t: fs.statSync(path.join(dir, n)).mtimeMs };
        } catch {
          return null; // 别的号刚删掉了这张
        }
      })
      .filter(Boolean)
      .sort((a, b) => b.t - a.t)
      .slice(40);
    for (const { n } of old) fs.rmSync(path.join(dir, n), { force: true });
  } catch {}
  for (const f of netFailures.slice(-4)) {
    let body = '';
    try {
      const res = await cdp.send('Network.getResponseBody', { requestId: f.requestId }, 5000);
      body = String(res.base64Encoded ? Buffer.from(res.body, 'base64').toString('utf8') : res.body || '')
        .replace(/\s+/g, ' ')
        .slice(0, 240);
    } catch {}
    parts.push(`HTTP ${f.status} ${f.url} ${body}`);
  }
  return parts.length ? ` ｜ ${parts.join(' ｜ ')}` : '';
}

/** AI Studio 页面「真正就绪」：导航后满 10 秒、模型选择器有名字、没有加载圈，连续两次检查都满足 */
async function waitForAistudioSettled(cdp, navStartedAt, deadline) {
  const probe = `(() => {
    const visible = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
    const picker = Array.from(document.querySelectorAll(
      'ms-model-selector button, ms-model-selector-v3 button, [data-test-id*="model-selector" i] button, button.model-selector-card'
    )).find(visible);
    const label = picker ? (picker.innerText || picker.textContent || '').replace(/\\s+/g, ' ').trim() : '';
    const loading = Array.from(document.querySelectorAll(
      'mat-progress-bar, mat-spinner, mat-progress-spinner, .loading-indicator, [role="progressbar"]'
    )).some((el) => visible(el) && !el.closest('ms-chat-turn'));
    return { label, loading };
  })()`;
  let readyTicks = 0;
  while (Date.now() < deadline) {
    const st = await cdp.evalJs(probe).catch(() => null);
    const ready = st && st.label && /gemini|flash|pro|ultra/i.test(st.label) && !st.loading;
    readyTicks = ready ? readyTicks + 1 : 0;
    if (readyTicks >= 2 && Date.now() - navStartedAt >= 10000) return true;
    await sleep(800);
  }
  return false;
}

async function closeWatcherAccount(accountId) {
  if (!ACCOUNT_ID_RE.test(accountId)) {
    throw new Error(`无效的账号 ID: ${accountId}`);
  }
  // 关浏览器前先关掉这个号上留着追问的对话与活跃委派标签页，免得它们空占着号直到超时
  for (const [sid, sess] of Array.from(aistudioSessions.entries())) {
    if (sess.accountId === accountId) await closeAistudioSession(sid);
  }
  for (const [tid, tab] of Array.from(delegateTabs.entries())) {
    if (tab.accountId === accountId) await closeDelegateTab(tid);
  }
  syncAccountActiveState(accountId);
  const entry = browserPool.get(accountId);
  if (!entry) return { ok: true, closed: false };
  browserPool.delete(accountId);
  await closeChromeGracefully(entry.proc, entry.port);
  return { ok: true, closed: true };
}

const activeAccounts = new Set();
const inFlightAccountCounts = new Map();
const pendingIdleCloses = new Set();
// 每个号各排各的队：三个号各有一个无头 Chrome，互不干扰，可以同时跑；同一个号内仍按先后执行
const accountQueues = new Map();
function enqueueForAccount(acctId, task) {
  const prev = accountQueues.get(acctId) || Promise.resolve();
  const next = prev.then(task, task);
  const settled = next.catch(() => {});
  accountQueues.set(acctId, settled);
  settled.then(() => {
    if (accountQueues.get(acctId) === settled) accountQueues.delete(acctId);
  });
  return next;
}
async function waitAllAccountQueues() {
  await Promise.all(Array.from(accountQueues.values()));
}

// 这个号上是否有留着追问的 AI Studio 对话：有就不能被共享页续接、投递抢走同一个标签页，也不能被空闲回收
const accountHasKeptSession = (acctId) => Array.from(aistudioSessions.values()).some((x) => x.accountId === acctId);
const accountHasKeptDelegateTab = (acctId) => Array.from(delegateTabs.values()).some((x) => x.accountId === acctId);
const accountHasActiveHold = (acctId) => accountHasKeptSession(acctId) || accountHasKeptDelegateTab(acctId);
function syncAccountActiveState(acctId) {
  if (!acctId) return;
  if ((inFlightAccountCounts.get(acctId) || 0) > 0 || accountHasActiveHold(acctId)) {
    activeAccounts.add(acctId);
  } else {
    activeAccounts.delete(acctId);
  }
}
function beginAccountWork(acctId) {
  if (!acctId) return;
  inFlightAccountCounts.set(acctId, (inFlightAccountCounts.get(acctId) || 0) + 1);
  activeAccounts.add(acctId);
}
function endAccountWork(acctId) {
  if (!acctId) return;
  const next = (inFlightAccountCounts.get(acctId) || 0) - 1;
  if (next > 0) inFlightAccountCounts.set(acctId, next);
  else inFlightAccountCounts.delete(acctId);
  syncAccountActiveState(acctId);
}
function extractGeminiConvId(url = '') {
  return (String(url || '').match(/\/app\/([A-Za-z0-9_-]+)/) || [])[1] || '';
}
function hasLiveDelegateTabForResume(acctId, taskId, url = '') {
  const cleanId = String(taskId || '').trim();
  if (!cleanId) return false;
  const tab = delegateTabs.get(cleanId);
  if (!tab || tab.accountId !== acctId) return false;
  const expectedConvId = extractGeminiConvId(url);
  if (!expectedConvId || tab.convId !== expectedConvId) return false;
  return Boolean(tab.cdp && tab.cdp.ws && tab.cdp.ws.readyState === WebSocket.OPEN);
}
function findDelegateTabKeyByUrl(cleanUrl = '') {
  if (!cleanUrl) return '';
  const urlConvId = extractGeminiConvId(cleanUrl);
  for (const [tid, tab] of delegateTabs.entries()) {
    if ((urlConvId && tab.convId === urlConvId) || tab.chatUrl === cleanUrl) {
      return tid;
    }
  }
  return '';
}
function resolveDelegateTabAccount(taskId, url = '', fallbackAccountId = '') {
  const cleanId = String(taskId || '').trim();
  if (cleanId && delegateTabs.has(cleanId)) {
    return delegateTabs.get(cleanId).accountId || '';
  }
  const byUrlKey = findDelegateTabKeyByUrl(String(url || '').trim());
  if (byUrlKey) {
    return delegateTabs.get(byUrlKey)?.accountId || '';
  }
  return String(fallbackAccountId || '').trim();
}
const SESSION_IDLE_MS = 10 * 60 * 1000;

async function closeDelegateTab(taskId, url = '') {
  const cleanId = String(taskId || '').trim();
  const cleanUrl = String(url || '').trim();
  const key = (cleanId && delegateTabs.has(cleanId)) ? cleanId : findDelegateTabKeyByUrl(cleanUrl);
  if (!key) return { ok: true, closed: false };
  const tab = delegateTabs.get(key);
  delegateTabs.delete(key);
  try {
    tab.cdp?.close();
  } catch {}
  await closeIsolatedPageTarget(tab.port, tab.targetId);
  syncAccountActiveState(tab.accountId);
  const poolEntry = browserPool.get(tab.accountId);
  if (poolEntry) poolEntry.lastUsedAt = Date.now();
  return { ok: true, closed: true, task_id: key, account_id: tab.accountId };
}

async function closeAistudioSession(sessionId) {
  const sess = aistudioSessions.get(sessionId);
  if (!sess) return { ok: true, closed: false };
  aistudioSessions.delete(sessionId);
  try {
    await sess.cdp.send('Page.navigate', { url: 'about:blank' }, 4000);
  } catch {}
  try {
    sess.cdp.close();
  } catch {}
  syncAccountActiveState(sess.accountId);
  const poolEntry = browserPool.get(sess.accountId);
  if (poolEntry) poolEntry.lastUsedAt = Date.now();
  return { ok: true, closed: true };
}

async function followupAistudioSession({ sessionId, promptText, timeoutMs = 180000, attachments = [] }) {
  const sess = aistudioSessions.get(sessionId);
  if (!sess) {
    return { ok: false, reason: 'session_gone', failure_stage: 'browser_connect', submission_state: 'not_sent', error: '这个追问对话已经关掉或过期' };
  }
  const cleanPrompt = String(promptText || '').trim();
  if (!cleanPrompt) return { ok: false, reason: 'empty_prompt', error: '追问内容不能为空' };
  const clampedTimeout = Math.max(15000, Math.min(Number(timeoutMs) || 180000, 1200000));
  const totalDeadline = Date.now() + clampedTimeout;
  sess.lastUsedAt = Date.now();
  const checked = validateAttachmentList(attachments);
  if (!checked.ok) return { ...checked, session_id: sessionId, account_id: sess.accountId };
  let res;
  try {
    // 并发隔离委派标签页巡检可能已把同号 Chrome 的焦点切走，追问前恢复前台焦点与焦点模拟
    await sess.cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true }).catch(() => {});
    await sess.cdp.send('Page.bringToFront').catch(() => {});
    let attachedCount = 0;
    if (checked.files.length > 0) {
      // 复审方要看的图片或截图：挂进同一个对话的输入框再发这一轮
      const att = await attachAistudioFiles(sess.cdp, checked.files);
      if (!att.ok) {
        // 图没挂上：对话本身还好好的，不关，交给上层决定不带图再问
        sess.lastUsedAt = Date.now();
        return { ...att, session_id: sessionId, account_id: sess.accountId, keep_session: true, failure_stage: 'attachments', submission_state: 'not_sent' };
      }
      attachedCount = att.count;
    }
    const attempt = () => sendAistudioTurn({
      cdp: sess.cdp,
      cleanPrompt,
      totalDeadline,
      clampedTimeout,
      inspectExpr: sess.inspectExpr,
      netFailures: sess.netFailures,
      accountId: sess.accountId,
      targetModel: sess.targetModel,
      targetThinking: sess.targetThinking,
      attachedCount,
    });
    res = await attempt();
    if (!res.ok && res.submission_state === 'not_sent' &&
        ['ui_not_ready','composer_lost'].includes(res.reason) && Date.now() + 6000 < totalDeadline) {
      await sleep(1200);
      res = await attempt();
    }
  } catch (err) {
    res = { ok: false, reason: 'error', error: '追问操作异常，发送状态未确认', failure_stage: 'transport', submission_state: 'unknown' };
  }
  sess.lastUsedAt = Date.now();
  if (!res.ok && res.reason === 'media_terms_required' && res.submission_state === 'not_sent') {
    // 条款框已被取消、这轮没发出去：对话还能用，留给上层不带图再问
    return { ...res, session_id: sessionId, account_id: sess.accountId, keep_session: true };
  }
  if (
    !res.ok &&
    res.can_resume_session &&
    res.partial_reply &&
    ['timeout', 'generation_internal_error', 'generation_service_unavailable'].includes(res.reason)
  ) {
    return { ...res, session_id: sessionId, account_id: sess.accountId, keep_session: true, resumable: true };
  }
  if (!res.ok) await closeAistudioSession(sessionId);
  return { ...res, session_id: res.ok ? sessionId : '', account_id: sess.accountId };
}

setInterval(() => {
  const now = Date.now();
  for (const [sid, sess] of Array.from(aistudioSessions.entries())) {
    if (now - sess.lastUsedAt > SESSION_IDLE_MS) {
      // 排到队里时可能刚追问完：轮到它时再看一眼，确实还闲着才关
      enqueueForAccount(sess.accountId, async () => {
        const cur = aistudioSessions.get(sid);
        if (cur && Date.now() - cur.lastUsedAt > SESSION_IDLE_MS) await closeAistudioSession(sid);
      }).catch(() => {});
    }
  }
  for (const [tid, tab] of Array.from(delegateTabs.entries())) {
    if (now - (tab.lastUsedAt || tab.createdAt || 0) > DELEGATE_TAB_IDLE_MS) {
      enqueueForAccount(tab.accountId, async () => {
        const cur = delegateTabs.get(tid);
        if (cur && Date.now() - (cur.lastUsedAt || cur.createdAt || 0) > DELEGATE_TAB_IDLE_MS) {
          await closeDelegateTab(tid);
        }
      }).catch(() => {});
    }
  }
}, 30 * 1000).unref();

// 定期回收空闲超过 IDLE_SHUTDOWN_MS（默认 3 分钟）的无头 Chrome，关闭排在该号自己的队列里，避免与正在跑的任务竞态
setInterval(() => {
  const now = Date.now();
  for (const [acctId, entry] of Array.from(browserPool.entries())) {
    if (activeAccounts.has(acctId) || (inFlightAccountCounts.get(acctId) || 0) > 0 || accountHasActiveHold(acctId) || pendingIdleCloses.has(acctId)) continue;
    if (now - entry.lastUsedAt > IDLE_SHUTDOWN_MS) {
      pendingIdleCloses.add(acctId);
      enqueueForAccount(acctId, async () => {
        try {
          const current = browserPool.get(acctId);
          if (!current || current !== entry || activeAccounts.has(acctId) || (inFlightAccountCounts.get(acctId) || 0) > 0 || accountHasActiveHold(acctId)) return;
          if (Date.now() - current.lastUsedAt <= IDLE_SHUTDOWN_MS) return;
          await closeWatcherAccount(acctId);
        } catch {
          // ignore idle cleanup errors
        } finally {
          pendingIdleCloses.delete(acctId);
        }
      });
    }
  }
}, 30 * 1000).unref();

// 一次并行关掉本进程拉起的所有 Chrome（池里的和还没进池的），控制在 Python 侧的等待时限内
async function killAllChromes() {
  for (const tab of delegateTabs.values()) {
    try { tab.cdp?.close(); } catch {}
  }
  delegateTabs.clear();
  const pooled = Array.from(browserPool.values()).filter((e) => e.proc);
  const procs = new Set(liveChromes);
  for (const e of pooled) procs.delete(e.proc);
  browserPool.clear();
  // 池里的先正常关（发命令加等退出共 2 秒，再强杀 0.9 秒），其余的直接收掉；加上排队清空最多 6 秒，约 9 秒，仍在 Python 侧 10 秒等待内
  await Promise.all([
    ...pooled.map((e) => closeChromeGracefully(e.proc, e.port, 2000, 800)),
    ...Array.from(procs).map((p) => killProcessGroupAndWait(p, 1500)),
  ]).catch(() => {});
}

let exiting = false;
async function gracefulExit(code = 0) {
  if (exiting) return;
  exiting = true;
  try {
    await killAllChromes();
  } catch {}
  process.exit(code);
}

// 启动时清掉上一个工作进程被强杀后留下的无头 Chrome，免得它们占着号的资料夹
(async () => {
  try {
    const base = path.join(os.homedir(), '.gemini-local-mcp', 'watcher-profiles');
    for (const name of fs.readdirSync(base)) {
      // 排进这个号自己的队列：和刚进来的任务不抢同一个资料夹
      if (ACCOUNT_ID_RE.test(name)) {
        enqueueForAccount(name, () => killOrphanHeadlessOnProfile(path.join(base, name))).catch(() => {});
      }
    }
  } catch {}
})();

process.on('SIGTERM', () => {
  gracefulExit(0);
});
process.on('SIGINT', () => {
  gracefulExit(0);
});

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', (line) => {
  const trimmed = line.trim();
  if (!trimmed) return;
  let req;
  try {
    req = JSON.parse(trimmed);
  } catch {
    return;
  }
  const id = req.id || '';
  const run = async () => {
    try {
      if (req.cmd === 'shutdown') {
        // 先挡住新的 Chrome，再给手上的活最多 6 秒收尾（Python 侧只等 10 秒）
        exiting = true;
        await Promise.race([waitAllAccountQueues().catch(() => {}), sleep(6000)]);
        await killAllChromes();
        process.stdout.write(JSON.stringify({ id, ok: true, reason: 'shutdown' }) + '\n');
        process.exit(0);
      }
      if (req.cmd === 'close_account') {
        const res = await closeWatcherAccount(String(req.account_id || 'acct-1'));
        process.stdout.write(JSON.stringify({ id, ...res }) + '\n');
        return;
      }
      if (req.cmd === 'aistudio_web') {
        const acctId = String(req.account_id || 'acct-1');
        beginAccountWork(acctId);
        try {
          const res = await runAiStudioWebInHeadless({
            promptText: String(req.prompt_text || ''),
            attachments: Array.isArray(req.attachments) ? req.attachments : [],
            accountId: acctId,
            model: String(req.model || 'Pro'),
            thinking: String(req.thinking || 'high'),
            timeoutMs: Number(req.timeout_ms || 180000),
            keepSession: Boolean(req.keep_session),
          });
          process.stdout.write(JSON.stringify({ id, ...res }) + '\n');
        } finally {
          const poolEntry = browserPool.get(acctId);
          if (poolEntry) poolEntry.lastUsedAt = Date.now();
          endAccountWork(acctId);
        }
        return;
      }
      if (req.cmd === 'aistudio_followup') {
        const sid = String(req.session_id || '');
        const sessAcct = aistudioSessions.get(sid)?.accountId || '';
        if (sessAcct) beginAccountWork(sessAcct);
        try {
          const res = await followupAistudioSession({
            sessionId: sid,
            promptText: String(req.prompt_text || ''),
            timeoutMs: Number(req.timeout_ms || 180000),
            attachments: Array.isArray(req.attachments) ? req.attachments : [],
          });
          process.stdout.write(JSON.stringify({ id, ...res }) + '\n');
        } finally {
          if (sessAcct) {
            const poolEntry = browserPool.get(sessAcct);
            if (poolEntry) poolEntry.lastUsedAt = Date.now();
            endAccountWork(sessAcct);
          }
        }
        return;
      }
      if (req.cmd === 'aistudio_close') {
        const res = await closeAistudioSession(String(req.session_id || ''));
        process.stdout.write(JSON.stringify({ id, ...res }) + '\n');
        return;
      }
      if (req.cmd === 'close_delegate_tab') {
        const res = await closeDelegateTab(String(req.task_id || ''), String(req.url || ''));
        process.stdout.write(JSON.stringify({ id, ...res }) + '\n');
        return;
      }
      if (req.cmd === 'dispatch') {
        const acctId = String(req.account_id || 'acct-1');
        if (accountHasKeptSession(acctId)) {
          process.stdout.write(JSON.stringify({ id, ok: false, reason: 'account_busy', error: '这个号正被一次多轮复审占用', accountId: acctId }) + '\n');
          return;
        }
        activeAccounts.add(acctId);
        beginAccountWork(acctId);
        try {
          const res = await dispatchDelegateTaskInHeadless({
            taskId: String(req.task_id || ''),
            promptText: String(req.prompt_text || ''),
            mention: String(req.mention || APP_MENTION_NAME),
            attachments: Array.isArray(req.attachments) ? req.attachments : [],
            accountId: acctId,
            lockModel: req.lock_model === undefined || req.lock_model === null ? undefined : String(req.lock_model),
          });
          process.stdout.write(JSON.stringify({ id, ...res }) + '\n');
        } finally {
          const poolEntry = browserPool.get(acctId);
          if (poolEntry) poolEntry.lastUsedAt = Date.now();
          endAccountWork(acctId);
        }
        return;
      }
      if (req.cmd === 'resume') {
        const acctId = String(req.account_id || 'acct-1');
        if (accountHasKeptSession(acctId) && !hasLiveDelegateTabForResume(acctId, req.delegate_task_id, req.url)) {
          process.stdout.write(JSON.stringify({ id, ok: false, reason: 'account_busy', error: '这个号正被一次多轮复审占用', accountId: acctId }) + '\n');
          return;
        }
        activeAccounts.add(acctId);
        beginAccountWork(acctId);
        try {
          const res = await performResumeInHeadless({
            url: String(req.url || ''),
            accountId: acctId,
            lastFingerprint: String(req.last_fingerprint || ''),
            lastFingerprintHash: String(req.last_fingerprint_hash || ''),
            pollMode: Boolean(req.poll_mode),
            lockModel: req.lock_model === undefined || req.lock_model === null ? undefined : String(req.lock_model),
            delegateTaskId: req.delegate_task_id ? String(req.delegate_task_id) : '',
            delegatePrompt: req.delegate_prompt ? String(req.delegate_prompt) : '',
            resumeAttemptId: String(req.resume_attempt_id || ''),
            observePending: req.observe_pending && typeof req.observe_pending === 'object' ? req.observe_pending : null,
          });
          process.stdout.write(JSON.stringify({ id, ...res }) + '\n');
        } finally {
          const poolEntry = browserPool.get(acctId);
          if (poolEntry) poolEntry.lastUsedAt = Date.now();
          endAccountWork(acctId);
        }
        return;
      }
      if (req.cmd === 'delete_chat') {
        const acctId = String(req.account_id || 'acct-1');
        if (accountHasKeptSession(acctId)) {
          process.stdout.write(JSON.stringify({ id, ok: false, deleted: false, reason: 'account_busy', error: '这个号正被一次多轮复审占用', accountId: acctId }) + '\n');
          return;
        }
        activeAccounts.add(acctId);
        beginAccountWork(acctId);
        try {
          const res = await deleteGeminiChatInHeadless({
            url: String(req.url || ''),
            accountId: acctId,
          });
          process.stdout.write(JSON.stringify({ id, ...res }) + '\n');
        } finally {
          const poolEntry = browserPool.get(acctId);
          if (poolEntry) poolEntry.lastUsedAt = Date.now();
          endAccountWork(acctId);
        }
        return;
      }
      process.stdout.write(JSON.stringify({ id, ok: false, reason: `unknown_cmd:${req.cmd}` }) + '\n');
    } catch (err) {
      process.stdout.write(
        JSON.stringify({ id, ok: false, reason: 'error', error: String(err?.message || err) }) + '\n'
      );
    }
  };
  // 按号排队：追问和关闭对话排在这个对话所在的号上；不带号的命令（关机）单独跑
  let acctKey = '';
  if (req.cmd === 'aistudio_followup' || req.cmd === 'aistudio_close') {
    acctKey = aistudioSessions.get(String(req.session_id || ''))?.accountId || '';
  } else if (req.cmd === 'close_delegate_tab') {
    acctKey = resolveDelegateTabAccount(req.task_id, req.url, req.account_id);
  } else if (req.cmd !== 'shutdown') {
    acctKey = String(req.account_id || 'acct-1');
  }
  if (acctKey) enqueueForAccount(acctKey, run);
  else run();
});

rl.on('close', () => {
  gracefulExit(0);
});
