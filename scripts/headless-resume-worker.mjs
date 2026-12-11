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
import { spawn } from 'node:child_process';

const APP_MENTION_NAME = 'Web AI Local MCP';
const RESUME_SUFFIX = '继续';
const SENTINEL = '[NEED_MCP_RESUME]';
const IDLE_SHUTDOWN_MS = Math.max(
  30 * 1000,
  Number(process.env.MCP_WATCHER_IDLE_EXIT_MS) || 3 * 60 * 1000
);
const _parsedMaxOldSpace = Number.parseInt(process.env.MCP_WATCHER_MAX_OLD_SPACE_MB || '', 10);
const MAX_OLD_SPACE_MB = Number.isFinite(_parsedMaxOldSpace) ? Math.max(256, _parsedMaxOldSpace) : 384;
const GEMINI_URL_RE = /^https:\/\/gemini\.google\.com\/(?:u\/\d+\/)?app\/[A-Za-z0-9_-]+(?:[?#].*)?$/;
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

function buildHeadlessLaunchArgs({ binaryPath, port, userDataDir, windowSize = '1366,900' }) {
  const isShell = isChromeHeadlessShellBinary(binaryPath);
  const args = [];
  if (!isShell) {
    args.push('--headless=new');
  }
  args.push(
    `--remote-debugging-port=${port}`,
    `--user-data-dir=${userDataDir}`,
    '--profile-directory=Default',
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-default-apps',
    '--disable-background-networking',
    '--disable-sync',
    '--disable-gpu',
    '--disable-extensions',
    '--disable-translate',
    '--metrics-recording-only',
    '--mute-audio',
    '--renderer-process-limit=2',
    `--js-flags=--max-old-space-size=${MAX_OLD_SPACE_MB}`,
    '--disable-blink-features=AutomationControlled',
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

async function killProcessGroupAndWait(proc, waitMs = 1800) {
  if (!proc || proc.exitCode !== null) return;
  try {
    process.kill(-proc.pid, 'SIGTERM');
  } catch {
    try {
      proc.kill('SIGTERM');
    } catch {}
  }
  const deadline = Date.now() + waitMs;
  while (proc.exitCode === null && Date.now() < deadline) {
    await sleep(100);
  }
  if (proc.exitCode === null) {
    killProcessGroup(proc, true);
    await sleep(100);
  }
}

async function fetchJson(url, timeoutMs = 4000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(url, { signal: ctrl.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } finally {
    clearTimeout(timer);
  }
}

async function waitForTarget(port, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const list = await fetchJson(`http://127.0.0.1:${port}/json/list`, 2000);
      const page = list.find((t) => t.type === 'page' && t.webSocketDebuggerUrl);
      if (page) return page;
    } catch {}
    await sleep(250);
  }
  throw new Error(`CDP 端口 ${port} 超时未就绪`);
}

class CdpClient {
  constructor(wsUrl) {
    this.wsUrl = wsUrl;
    this.ws = null;
    this.seq = 1;
    this.pending = new Map();
  }

  async connect() {
    this.ws = new WebSocket(this.wsUrl);
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('CDP WebSocket 连接超时')), 10000);
      this.ws.addEventListener(
        'open',
        () => {
          clearTimeout(timer);
          resolve();
        },
        { once: true }
      );
      this.ws.addEventListener(
        'error',
        (ev) => {
          clearTimeout(timer);
          reject(new Error(ev?.message || 'CDP WebSocket 错误'));
        },
        { once: true }
      );
    });
    this.ws.addEventListener('message', (ev) => {
      try {
        const msg = JSON.parse(String(ev.data));
        if (msg.id && this.pending.has(msg.id)) {
          const { resolve, reject, timer } = this.pending.get(msg.id);
          clearTimeout(timer);
          this.pending.delete(msg.id);
          if (msg.error) reject(new Error(msg.error.message || JSON.stringify(msg.error)));
          else resolve(msg.result);
        }
      } catch {}
    });
    this.ws.addEventListener('close', () => {
      for (const { reject, timer } of this.pending.values()) {
        clearTimeout(timer);
        reject(new Error('CDP WebSocket 已关闭'));
      }
      this.pending.clear();
    });
  }

  send(method, params = {}, timeoutMs = 15000) {
    return new Promise((resolve, reject) => {
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
        reject(new Error('CDP 未连接'));
        return;
      }
      const id = this.seq++;
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP 方法超时: ${method}`));
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async evalJs(expression, timeoutMs = 15000) {
    const res = await this.send(
      'Runtime.evaluate',
      { expression, returnByValue: true, awaitPromise: true },
      timeoutMs
    );
    if (res?.exceptionDetails) {
      const desc = res.exceptionDetails.exception?.description || res.exceptionDetails.text || 'JS eval error';
      throw new Error(desc);
    }
    return res?.result?.value;
  }

  close() {
    try {
      if (this.ws) this.ws.close();
    } catch {}
    this.ws = null;
  }
}

function isProfileLockedByLiveProcess(profileDir) {
  const lockPath = path.join(profileDir, 'SingletonLock');
  let target = '';
  try {
    target = fs.readlinkSync(lockPath);
  } catch {
    return false;
  }
  const str = String(target);
  const idx = str.lastIndexOf('-');
  if (idx <= 0) return true;
  const lockHost = str.slice(0, idx);
  const pidStr = str.slice(idx + 1);
  if (!/^\d+$/.test(pidStr)) return true;
  const localHost = os.hostname();
  if (localHost && lockHost && lockHost !== localHost) return true;
  const pid = Number(pidStr);
  if (!Number.isInteger(pid) || pid <= 0) return true;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    // EPERM means the process exists (owned by another user); ESRCH means stale symlink
    return err && err.code === 'EPERM';
  }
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
    const target = await waitForTarget(freePort, 12000);
    const cdp = new CdpClient(target.webSocketDebuggerUrl);
    await cdp.connect();
    try {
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
      await cdp.send('Browser.close', {}, 2000).catch(() => {});
      return googleCookies;
    } finally {
      cdp.close();
    }
  } finally {
    await killProcessGroupAndWait(proc, 1800);
  }
}

// Per-account warm headless Chrome pool
const browserPool = new Map(); // accountId -> { proc, port, lastUsedAt, cookiesSynced }

async function ensureWatcherBrowser(accountId, forceSyncCookies = false) {
  let entry = browserPool.get(accountId);
  if (entry && entry.proc && entry.proc.exitCode === null) {
    try {
      await fetchJson(`http://127.0.0.1:${entry.port}/json/version`, 2000);
      entry.lastUsedAt = Date.now();
      if (forceSyncCookies) {
        await injectCookiesIntoBrowser(entry.port, accountId);
        entry.cookiesSynced = true;
      }
      return entry;
    } catch {
      await killProcessGroupAndWait(entry.proc, 1200);
      browserPool.delete(accountId);
    }
  }

  const chromeBin = findChromeBinary({ preferHeadlessShell: true });
  const watcherDir = getWatcherProfileDir(accountId);
  if (isProfileLockedByLiveProcess(watcherDir)) {
    const lockErr = new Error(`账号 ${accountId} 正在进行登录或被其他 Chrome 窗口占用，请完成登录后关闭该窗口`);
    lockErr.code = 'LOGIN_IN_PROGRESS';
    throw lockErr;
  }
  const hasExistingCookies = fs.existsSync(path.join(watcherDir, 'Default', 'Cookies'));
  const port = await pickFreePort();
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
  try {
    await waitForTarget(port, 15000);
    entry = { proc, port, lastUsedAt: Date.now(), cookiesSynced: hasExistingCookies };
    browserPool.set(accountId, entry);

    // 仅在首次初始化（尚无本地 Cookies DB）或强制重同步时从外部账号目录复制 Cookie，
    // 避免覆盖用户直接在 watcher-profiles 中登录的原生 DBSC 持久会话。
    if (forceSyncCookies || !hasExistingCookies) {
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

function buildInspectPageExpr(expectedConvId = '') {
  return `(() => {
  const href = String(location.href || '');
  const pathname = String(location.pathname || '');
  const expectedId = ${JSON.stringify(String(expectedConvId || ''))};
  const convMatch = pathname.match(/^\\/(?:u\\/\\d+\\/)?app\\/([A-Za-z0-9_-]+)(?:\\/|$)/);
  const onTargetConv = !expectedId || Boolean(convMatch && convMatch[1] === expectedId);
  const onBareAppHome = /^\\/(?:u\\/\\d+\\/)?app\\/?$/.test(pathname);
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
  const composerSelectors = [
    'rich-textarea div.ql-editor[contenteditable="true"]',
    'input-container div.ql-editor[contenteditable="true"]',
    'main div.ql-editor[contenteditable="true"]',
    'main [role="textbox"][contenteditable="true"]',
  ];
  let composerFound = false;
  let composerText = '';
  for (const sel of composerSelectors) {
    const el = document.querySelector(sel);
    if (el) {
      composerFound = true;
      composerText = (el.innerText || el.textContent || '').trim();
      break;
    }
  }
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
    composerFound,
    composerText,
    hasSentinel,
    fingerprint,
  };
})()`;
}

async function performResumeInHeadless({ url, accountId, lastFingerprint = '', pollMode = false }) {
  if (!GEMINI_URL_RE.test(url)) {
    throw new Error('安全拦截：仅允许监听 https://gemini.google.com/app/... 会话链接');
  }
  if (!ACCOUNT_ID_RE.test(accountId)) {
    throw new Error(`无效的账号 ID: ${accountId}`);
  }
  const expectedConvId = (url.match(/\/app\/([A-Za-z0-9_-]+)/) || [])[1] || '';
  const inspectExpr = buildInspectPageExpr(expectedConvId);

  const runAttempt = async (forceSync) => {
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
    const cdp = new CdpClient(target.webSocketDebuggerUrl);
    await cdp.connect();
    try {
      await cdp.send('Page.enable');
      await cdp.send('Runtime.enable');
      await cdp.send('Network.enable').catch(() => {});
      await cdp.send('Network.setBlockedURLs', { urls: BLOCKED_MEDIA_URL_PATTERNS }).catch(() => {});
      await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true });
      await cdp.send('Page.bringToFront');
      await cdp.send('Page.navigate', { url });

      // 等待目标会话内容与输入框完成水合，并立即识别未登录/跳回首页/账号不匹配
      let state = null;
      let bareHomeTicks = 0;
      const loadDeadline = Date.now() + 20000;
      while (Date.now() < loadDeadline) {
        await sleep(800);
        try {
          state = await cdp.evalJs(inspectExpr);
        } catch {
          // 页面跳转期间旧执行上下文可能销毁，继续重试直到新页面就绪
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
          if (bareHomeTicks >= 2) {
            return {
              ok: false,
              reason: 'wrong_account_or_missing',
              error: `账号 ${accountId} 无法打开该会话（被跳回 Gemini 首页，可能属于其他 Google 账号）`,
            };
          }
          continue;
        }
        bareHomeTicks = 0;
        if (state.onTargetConv && state.composerFound && state.respCount > 0 && state.latestTextLen > 0) {
          // 若尚未检测到暗号且未在生成中，多等 1 次短暂稳定帧，避免长会话最后一条消息尚未水合完
          if (!state.hasSentinel && !state.generating) {
            const prevLen = state.latestTextLen;
            const prevCount = state.respCount;
            await sleep(700);
            try {
              const settled = await cdp.evalJs(inspectExpr);
              if (settled) {
                state = settled;
                if (settled.latestTextLen !== prevLen || settled.respCount !== prevCount) {
                  await sleep(700);
                  const settled2 = await cdp.evalJs(inspectExpr).catch(() => null);
                  if (settled2) state = settled2;
                }
              }
            } catch {}
          }
          break;
        }
      }
      if (!state) {
        return { ok: false, reason: 'load_timeout', error: '会话页面加载超时' };
      }
      if (state.isLogin) {
        return {
          ok: false,
          reason: 'auth_required',
          error: `账号 ${accountId} 无头浏览器未登录或登录态已失效，请在设置面板点击「登录无头账号」完成一次登录`,
        };
      }
      if (expectedConvId && !state.onTargetConv) {
        return {
          ok: false,
          reason: 'wrong_account_or_missing',
          error: `账号 ${accountId} 无法打开该会话（页面未停留在目标会话）`,
        };
      }
      if (!state.composerFound) {
        return { ok: false, reason: 'no_composer', error: '未找到 Gemini 输入框' };
      }
      const fp = String(state.fingerprint || '');
      if (state.generating) {
        return { ok: pollMode, reason: 'still_generating', fingerprint: fp };
      }
      if (!state.hasSentinel) {
        return { ok: pollMode, reason: pollMode ? 'idle' : 'no_sentinel', fingerprint: fp };
      }
      if (lastFingerprint && fp && fp === lastFingerprint) {
        return { ok: true, reason: 'already_resumed', fingerprint: fp };
      }
      if (state.composerText && state.composerText.length > 0) {
        return { ok: false, reason: 'draft_present', fingerprint: fp };
      }

      // 聚焦主输入框并用真 CDP Input.insertText 输入 @Web AI Local MCP
      const focused = await cdp.evalJs(`(() => {
        const sels = [
          'rich-textarea div.ql-editor[contenteditable="true"]',
          'input-container div.ql-editor[contenteditable="true"]',
          'main div.ql-editor[contenteditable="true"]',
        ];
        for (const s of sels) {
          const el = document.querySelector(s);
          if (el) { el.focus(); el.click(); return true; }
        }
        return false;
      })()`);
      if (!focused) return { ok: false, reason: 'focus_failed' };

      await sleep(180);
      await cdp.send('Input.insertText', { text: `@${APP_MENTION_NAME}` });

      // 等待官方 @Web AI Local MCP 联想菜单出现并点击
      let picked = false;
      const menuDeadline = Date.now() + 5000;
      while (Date.now() < menuDeadline) {
        picked = await cdp.evalJs(`(() => {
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

      await sleep(picked ? 300 : 180);
      await cdp.send('Input.insertText', { text: ` ${RESUME_SUFFIX}` });
      await sleep(300);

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

      // 等待输入框清空或进入生成态，确认请求已发出后再切回 about:blank
      const confirmDeadline = Date.now() + 4500;
      let submitted = false;
      while (Date.now() < confirmDeadline) {
        await sleep(300);
        try {
          const post = await cdp.evalJs(inspectExpr);
          if (post && (post.generating || (post.composerFound && !post.composerText))) {
            submitted = true;
            break;
          }
        } catch {}
      }
      if (!submitted) {
        return { ok: false, reason: 'submit_unconfirmed' };
      }

      await sleep(400);
      return { ok: true, reason: 'resumed', pickedMention: !!picked, fingerprint: fp };
    } finally {
      // 切回 about:blank 释放页面持续渲染占用（无论是否触发发送）
      try {
        await cdp.send('Page.navigate', { url: 'about:blank' }, 4000);
      } catch {}
      cdp.close();
    }
  };

  const first = await runAttempt(false);
  if (!first.ok && first.reason === 'auth_required') {
    try {
      return await runAttempt(true);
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

async function dispatchDelegateTaskInHeadless({ taskId, promptText, mention, attachments, accountId }) {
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

  const totalDeadline = Date.now() + 75000;
  const isTimedOut = () => Date.now() >= totalDeadline;

  const runAttempt = async (forceCookieSync) => {
    if (isTimedOut()) {
      return { ok: false, reason: 'dispatch_timeout', error: 'CDP 投递超出总时间预算（75s）' };
    }
    const entry = await ensureChrome(accountId, { forceCookieSync });
    if (entry && entry.loginInProgress) {
      return {
        ok: false,
        needs_human: true,
        reason: 'login_in_progress',
        error: `账号 ${accountId} 正在登录窗口中，请先完成登录并退出登录窗口`,
      };
    }
    const target = await waitForTarget(entry.port);
    const cdp = new CdpClient(target.webSocketDebuggerUrl);
    await cdp.connect();

    try {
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
      await cdp.send('Page.navigate', { url: 'https://gemini.google.com/app' }, Math.min(20000, Math.max(3000, totalDeadline - Date.now())));

      const inspectHomeExpr = `(() => {
        const href = location.href || '';
        const isLogin = /accounts\\.google\\.com/i.test(href)
          || !!document.querySelector('input[type="password"], a[href*="accounts.google.com/ServiceLogin"]');
        const composerSels = [
          'rich-textarea div.ql-editor[contenteditable="true"]',
          'input-container div.ql-editor[contenteditable="true"]',
          'main div.ql-editor[contenteditable="true"]',
        ];
        let composer = null;
        for (const s of composerSels) {
          const el = document.querySelector(s);
          if (el) { composer = el; break; }
        }
        const generating = !!document.querySelector(
          'button[aria-label*="Stop" i], button[aria-label*="停止"], button.stop-button'
        );
        const uploading = !!document.querySelector(
          'mat-progress-spinner, [role="progressbar"], [aria-busy="true"], .uploading, .upload-progress'
        );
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
      const loadDeadline = Math.min(totalDeadline, Date.now() + 20000);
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
      if (isTimedOut()) {
        return { ok: false, reason: 'dispatch_timeout', error: '等待 Gemini 页面就绪超时' };
      }
      if (!state || !state.composerFound) {
        return { ok: false, needs_human: true, reason: 'no_composer', error: '未找到 Gemini 新对话输入框' };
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
        const sels = [
          'rich-textarea div.ql-editor[contenteditable="true"]',
          'input-container div.ql-editor[contenteditable="true"]',
          'main div.ql-editor[contenteditable="true"]',
        ];
        for (const s of sels) {
          const el = document.querySelector(s);
          if (el) { el.focus(); el.click(); return true; }
        }
        return false;
      })()`);
      if (!focused) return { ok: false, reason: 'focus_failed', error: '无法聚焦 Gemini 输入框' };

      await sleep(180);
      await cdp.send('Input.insertText', { text: `@${cleanMention}` });

      let picked = false;
      const menuDeadline = Math.min(totalDeadline - 4000, Date.now() + 5000);
      while (Date.now() < menuDeadline) {
        picked = await cdp.evalJs(`(() => {
          const target = ${JSON.stringify(cleanMention.toLowerCase())};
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

      if (!picked) {
        return {
          ok: false,
          needs_human: true,
          reason: 'mention_not_found',
          error: `未能在 Gemini 网页端选中 @${cleanMention} 扩展，请确认已启用该 MCP 连接器`,
        };
      }

      await sleep(300);
      await cdp.send('Input.insertText', { text: ` ${cleanPrompt}` });
      await sleep(350);

      // Verify prompt was actually inserted into the composer before clicking Send
      const preSend = await cdp.evalJs(inspectHomeExpr).catch(() => null);
      if (!preSend || !preSend.composerText || (cleanTaskId && !preSend.composerText.includes(cleanTaskId))) {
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
      while (Date.now() < confirmDeadline) {
        await sleep(400);
        try {
          const post = await cdp.evalJs(inspectHomeExpr);
          if (post) {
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

      // Let the outbound request and chat URL settle before navigating away in finally
      const settleDeadline = Math.min(totalDeadline, Date.now() + 2500);
      while (Date.now() < settleDeadline) {
        await sleep(350);
        try {
          const post = await cdp.evalJs(inspectHomeExpr);
          if (post && isConcreteChatUrl(post.href)) {
            chatUrl = post.href;
            if (Date.now() >= settleDeadline - 1200) break;
          }
        } catch {}
      }

      return {
        ok: true,
        reason: 'dispatched',
        taskId: cleanTaskId,
        pickedMention: true,
        attachedCount,
        chatUrl,
      };
    } finally {
      try {
        await cdp.send('Page.setInterceptFileChooserDialog', { enabled: false }, 2000);
      } catch {}
      try {
        await cdp.send('Page.navigate', { url: 'about:blank' }, 4000);
      } catch {}
      cdp.close();
    }
  };

  const first = await runAttempt(false);
  if (!first.ok && first.reason === 'auth_required' && !isTimedOut()) {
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

async function closeWatcherAccount(accountId) {
  if (!ACCOUNT_ID_RE.test(accountId)) {
    throw new Error(`无效的账号 ID: ${accountId}`);
  }
  const entry = browserPool.get(accountId);
  if (!entry) return { ok: true, closed: false };
  browserPool.delete(accountId);
  try {
    const target = await waitForTarget(entry.port, 1500);
    const cdp = new CdpClient(target.webSocketDebuggerUrl);
    await cdp.connect();
    try {
      await cdp.send('Browser.close', {}, 1500).catch(() => {});
    } finally {
      cdp.close();
    }
  } catch {}
  await killProcessGroupAndWait(entry.proc, 1800);
  return { ok: true, closed: true };
}

const activeAccounts = new Set();
const pendingIdleCloses = new Set();
let queue = Promise.resolve();

// 定期回收空闲超过 IDLE_SHUTDOWN_MS（默认 3 分钟）的无头 Chrome，所有关闭均经串行 queue 排队避免与 resume 竞态
setInterval(() => {
  const now = Date.now();
  for (const [acctId, entry] of Array.from(browserPool.entries())) {
    if (activeAccounts.has(acctId) || pendingIdleCloses.has(acctId)) continue;
    if (now - entry.lastUsedAt > IDLE_SHUTDOWN_MS) {
      pendingIdleCloses.add(acctId);
      queue = queue.then(async () => {
        try {
          const current = browserPool.get(acctId);
          if (!current || current !== entry || activeAccounts.has(acctId)) return;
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

async function shutdownAllAndWait() {
  const entries = Array.from(browserPool.values());
  browserPool.clear();
  await Promise.all(entries.map((entry) => killProcessGroupAndWait(entry.proc, 1500)));
}

let exiting = false;
async function gracefulExit(code = 0) {
  if (exiting) return;
  exiting = true;
  try {
    await shutdownAllAndWait();
  } catch {}
  process.exit(code);
}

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
  queue = queue.then(async () => {
    try {
      if (req.cmd === 'shutdown') {
        await shutdownAllAndWait();
        process.stdout.write(JSON.stringify({ id, ok: true, reason: 'shutdown' }) + '\n');
        process.exit(0);
      }
      if (req.cmd === 'close_account') {
        const res = await closeWatcherAccount(String(req.account_id || 'acct-1'));
        process.stdout.write(JSON.stringify({ id, ...res }) + '\n');
        return;
      }
      if (req.cmd === 'dispatch') {
        const acctId = String(req.account_id || 'acct-1');
        activeAccounts.add(acctId);
        try {
          const res = await dispatchDelegateTaskInHeadless({
            taskId: String(req.task_id || ''),
            promptText: String(req.prompt_text || ''),
            mention: String(req.mention || APP_MENTION_NAME),
            attachments: Array.isArray(req.attachments) ? req.attachments : [],
            accountId: acctId,
          });
          process.stdout.write(JSON.stringify({ id, ...res }) + '\n');
        } finally {
          const poolEntry = browserPool.get(acctId);
          if (poolEntry) poolEntry.lastUsedAt = Date.now();
          activeAccounts.delete(acctId);
        }
        return;
      }
      if (req.cmd === 'resume') {
        const acctId = String(req.account_id || 'acct-1');
        activeAccounts.add(acctId);
        try {
          const res = await performResumeInHeadless({
            url: String(req.url || ''),
            accountId: acctId,
            lastFingerprint: String(req.last_fingerprint || ''),
            pollMode: Boolean(req.poll_mode),
          });
          process.stdout.write(JSON.stringify({ id, ...res }) + '\n');
        } finally {
          const poolEntry = browserPool.get(acctId);
          if (poolEntry) poolEntry.lastUsedAt = Date.now();
          activeAccounts.delete(acctId);
        }
        return;
      }
      process.stdout.write(JSON.stringify({ id, ok: false, reason: `unknown_cmd:${req.cmd}` }) + '\n');
    } catch (err) {
      process.stdout.write(
        JSON.stringify({ id, ok: false, reason: 'error', error: String(err?.message || err) }) + '\n'
      );
    }
  });
});

rl.on('close', () => {
  gracefulExit(0);
});
