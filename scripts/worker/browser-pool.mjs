#!/usr/bin/env node
/**
 * Playwright-core persistent browser pool for web-ai-local-mcp v3.0.
 *
 * Replaces ~650 lines of raw CDP port-picking, WebSocket framing, Target.createTarget,
 * and orphan Chrome process-group management with Playwright's native
 * `chromium.launchPersistentContext()` + per-account serial task queues.
 */

import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { chromium } from 'playwright-core';

export const ACCOUNT_ID_RE = /^[A-Za-z0-9_-]{1,32}$/;
export const STATE_ROOT = path.join(os.homedir(), '.gemini-local-mcp');
export const PROFILES_ROOT = path.join(STATE_ROOT, 'watcher-profiles');

const IDLE_TTL_MS = Math.max(
  60_000,
  Number.parseInt(process.env.MCP_WATCHER_IDLE_TTL_MS || String(15 * 60_000), 10) || 15 * 60_000
);
export const MAX_DELEGATE_TABS_PER_ACCOUNT = Math.max(
  1,
  Number.parseInt(process.env.MCP_MAX_DELEGATE_TABS_PER_ACCOUNT || '3', 10) || 3
);

function _isPidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 1) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return err?.code === 'EPERM';
  }
}

export function checkProfileLockState(userDataDir) {
  const loginMarker = path.join(userDataDir, 'LOGIN_IN_PROGRESS');
  if (fs.existsSync(loginMarker)) {
    const err = new Error(`Profile login in progress: ${userDataDir}`);
    err.code = 'login_in_progress';
    throw err;
  }
  const lockPath = path.join(userDataDir, 'SingletonLock');
  try {
    const target = fs.readlinkSync(lockPath);
    const m = String(target || '').match(/-(\d+)$/);
    const pid = m ? Number.parseInt(m[1], 10) : 0;
    if (pid > 1 && _isPidAlive(pid)) {
      const err = new Error(`Profile locked by active process ${pid}: ${userDataDir}`);
      err.code = 'profile_locked';
      throw err;
    }
    // Stale SingletonLock from a dead process — only unlink when a valid PID was parsed
    if (m && pid > 1) {
      for (const name of ['SingletonLock', 'SingletonSocket', 'SingletonCookie']) {
        try { fs.unlinkSync(path.join(userDataDir, name)); } catch {}
      }
    }
  } catch (err) {
    if (err?.code === 'login_in_progress' || err?.code === 'profile_locked') throw err;
    // ENOENT or not a symlink — no active lock
  }
}

export function cleanupOrphanHeadlessChrome(profileRoot) {
  if (process.platform === 'win32' || !profileRoot) return 0;
  let cleaned = 0;
  try {
    const out = execFileSync('ps', ['-eo', 'pid=,ppid=,command='], { encoding: 'utf8', timeout: 3000 });
    const cleanRoot = String(profileRoot).replace(/\/+$/, '');
    const escRoot = cleanRoot.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const dirArgRe = new RegExp(`--user-data-dir=${escRoot}(?:/|\\s|$)`);
    for (const rawLine of out.split(/\r?\n/)) {
      const line = rawLine.trim();
      if (!line || !dirArgRe.test(line) || !line.includes('--headless')) continue;
      const m = line.match(/^(\d+)\s+(\d+)\s+/);
      if (!m) continue;
      const pid = Number.parseInt(m[1], 10);
      const ppid = Number.parseInt(m[2], 10);
      if (ppid === 1 && pid > 1 && pid !== process.pid) {
        try {
          process.kill(pid, 'SIGTERM');
          cleaned += 1;
        } catch {}
      }
    }
  } catch {
    // Best-effort cleanup only
  }
  return cleaned;
}

const CHROME_CANDIDATES = [
  process.env.MCP_HEADLESS_CHROME_BIN || '',
  process.env.MCP_CHROME_PATH || '',
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  '/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary',
  '/Applications/Chromium.app/Contents/MacOS/Chromium',
  '/Applications/Brave Browser.app/Contents/MacOS/Brave Browser',
  '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
  '/usr/bin/google-chrome',
  '/usr/bin/google-chrome-stable',
  '/usr/bin/chromium',
  '/usr/bin/chromium-browser',
].filter(Boolean);

export function isExecutableFile(filePath) {
  try {
    const st = fs.statSync(filePath);
    if (!st.isFile()) return false;
    fs.accessSync(filePath, fs.constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

export function findChromeBinary() {
  for (const candidate of CHROME_CANDIDATES) {
    if (isExecutableFile(candidate)) return candidate;
  }
  return '';
}

export function sanitizeAccountId(accountId) {
  const clean = String(accountId || 'acct-1').trim();
  if (!ACCOUNT_ID_RE.test(clean)) {
    throw new Error(`Invalid account_id: ${clean}`);
  }
  return clean;
}

const MAC_PLATFORM_VERSION = (() => {
  if (process.platform !== 'darwin') return '';
  try {
    return execFileSync('sw_vers', ['-productVersion'], { encoding: 'utf8', timeout: 3000 }).trim() || '15.0.0';
  } catch {
    return '15.0.0';
  }
})();

const _chromeMajorCache = new Map();
function chromeMajorVersion(binaryPath) {
  const key = String(binaryPath || '');
  if (_chromeMajorCache.has(key)) return _chromeMajorCache.get(key);
  let major = '140';
  try {
    if (key) {
      const out = execFileSync(key, ['--version'], { encoding: 'utf8', timeout: 3000 });
      const m = out.match(/(\d+)\.\d+\.\d+\.\d+/);
      if (m) major = m[1];
    }
  } catch {
    // fallback to default major
  }
  _chromeMajorCache.set(key, major);
  return major;
}

/**
 * Strip `HeadlessChrome` from User-Agent and Sec-CH-UA client hints.
 * Google AI Studio's GenerateAccessToken rejects HeadlessChrome UAs with 401/403
 * ("The caller does not have permission" / "权限遭拒").
 */
export function buildHumanUserAgent(binaryPath) {
  const major = chromeMajorVersion(binaryPath);
  const isMac = process.platform === 'darwin';
  return {
    userAgent: isMac
      ? `Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${major}.0.0.0 Safari/537.36`
      : `Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${major}.0.0.0 Safari/537.36`,
    userAgentMetadata: {
      brands: [
        { brand: 'Google Chrome', version: major },
        { brand: 'Chromium', version: major },
        { brand: 'Not)A;Brand', version: '24' },
      ],
      fullVersion: `${major}.0.0.0`,
      platform: isMac ? 'macOS' : 'Linux',
      platformVersion: isMac ? (MAC_PLATFORM_VERSION || '15.0.0') : '6.0.0',
      architecture: process.arch === 'arm64' ? 'arm' : 'x86',
      model: '',
      mobile: false,
    },
  };
}

export async function enableFocusEmulation(page, binaryPath = '') {
  try {
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('Emulation.setFocusEmulationEnabled', { enabled: true });
    const ua = buildHumanUserAgent(binaryPath || findChromeBinary());
    await cdp.send('Network.setUserAgentOverride', {
      ...ua,
      acceptLanguage: 'zh-CN,zh;q=0.9,en;q=0.8',
    }).catch(() => {});
    page.once('close', () => {
      cdp.detach().catch(() => {});
    });
  } catch {
    // Non-fatal: Chromium headless still works without explicit focus emulation
  }
}

export class BrowserPool {
  constructor({
    executablePath = '',
    profileRoot = PROFILES_ROOT,
    headless = true,
    isAccountPinned = () => false,
  } = {}) {
    this._executablePath = executablePath;
    this._profileRoot = profileRoot;
    this._headless = headless;
    this._isAccountPinned = isAccountPinned;
    /** @type {Map<string, { context: import('playwright-core').BrowserContext, lastUsedAt: number, activeWork: number }>} */
    this._pool = new Map();
    /** @type {Map<string, Promise<{ context: import('playwright-core').BrowserContext, lastUsedAt: number, activeWork: number }>>} */
    this._launching = new Map();
    /** @type {Map<string, Promise<any>>} */
    this._queues = new Map();
    /** @type {Map<string, { page: import('playwright-core').Page, accountId: string, url: string, lastUsedAt?: number }>} */
    this.delegateTabs = new Map();
    /** @type {Map<string, string>} */
    this._taskAccounts = new Map();
    this._closing = false;

    cleanupOrphanHeadlessChrome(this._profileRoot);

    this._sweeper = setInterval(() => {
      this._evictIdle().catch(() => {});
    }, 60_000);
    if (typeof this._sweeper.unref === 'function') this._sweeper.unref();
  }

  _resolveExecutable() {
    const bin = this._executablePath || findChromeBinary();
    if (!bin) {
      throw new Error('No Chrome/Chromium executable found (set MCP_HEADLESS_CHROME_BIN)');
    }
    return bin;
  }

  _profileDirFor(accountId) {
    const clean = sanitizeAccountId(accountId);
    const dir = path.join(this._profileRoot, clean);
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    try {
      fs.chmodSync(dir, 0o700);
    } catch {
      // Best-effort tighten permissions on existing directory
    }
    return dir;
  }

  enqueue(accountId, task) {
    const key = sanitizeAccountId(accountId);
    const prev = this._queues.get(key) || Promise.resolve();
    const next = prev.catch(() => {}).then(task);
    // Attach .catch(() => {}) on the internal queue tail so rejected tasks never emit UnhandledPromiseRejection
    const tracked = next
      .catch(() => {})
      .finally(() => {
        if (this._queues.get(key) === tracked) {
          this._queues.delete(key);
        }
      });
    this._queues.set(key, tracked);
    return next;
  }

  async waitAllQueues(timeoutMs = 6000) {
    const all = Promise.allSettled(Array.from(this._queues.values()));
    await Promise.race([
      all,
      new Promise((resolve) => setTimeout(resolve, timeoutMs)),
    ]);
  }

  async getContext(accountId) {
    if (this._closing) throw new Error('BrowserPool is shutting down');
    const key = sanitizeAccountId(accountId);
    const existing = this._pool.get(key);
    if (existing) {
      try {
        existing.context.pages();
        existing.lastUsedAt = Date.now();
        return existing;
      } catch {
        this._pool.delete(key);
      }
    }

    const inflight = this._launching.get(key);
    if (inflight) {
      return await inflight;
    }

    const launchPromise = (async () => {
      const executablePath = this._resolveExecutable();
      const userDataDir = this._profileDirFor(key);
      checkProfileLockState(userDataDir);
      const ua = buildHumanUserAgent(executablePath);
      const context = await chromium.launchPersistentContext(userDataDir, {
        executablePath,
        headless: this._headless,
        userAgent: ua.userAgent,
        viewport: { width: 1366, height: 900 },
        // CRITICAL: use ignoreDefaultArgs: true with explicit clean Chrome args.
        // Playwright's default flags (--use-mock-keychain, --password-store=basic,
        // --enable-automation, --enable-features=...SkipListAccountsWithoutGaiaCookies,
        // --disable-features=ThirdPartyStoragePartitioning,...) both wipe macOS Keychain
        // cookies AND cause Google AI Studio GenerateAccessToken to return 403 permission_denied.
        ignoreDefaultArgs: true,
        args: [
          ...(this._headless ? ['--headless=new'] : []),
          '--remote-debugging-pipe',
          `--user-data-dir=${userDataDir}`,
          `--user-agent=${ua.userAgent}`,
          '--profile-directory=Default',
          '--disable-blink-features=AutomationControlled',
          '--no-first-run',
          '--no-default-browser-check',
          '--window-size=1366,900',
          '--mute-audio',
          '--disable-background-timer-throttling',
          '--disable-backgrounding-occluded-windows',
          '--disable-renderer-backgrounding',
        ],
      });
      if (this._closing) {
        await context.close().catch(() => {});
        throw new Error('BrowserPool is shutting down');
      }
      const entry = { context, lastUsedAt: Date.now(), activeWork: 0 };
      context.on('close', () => {
        if (this._pool.get(key) === entry) {
          this._pool.delete(key);
        }
      });
      this._pool.set(key, entry);
      return entry;
    })();

    this._launching.set(key, launchPromise);
    try {
      return await launchPromise;
    } finally {
      if (this._launching.get(key) === launchPromise) {
        this._launching.delete(key);
      }
    }
  }

  async openIsolatedPage(accountId) {
    const entry = await this.getContext(accountId);
    entry.activeWork += 1;
    entry.lastUsedAt = Date.now();
    try {
      const page = await entry.context.newPage();
      await enableFocusEmulation(page, this._resolveExecutable());
      return { page, entry };
    } catch (err) {
      entry.activeWork = Math.max(0, entry.activeWork - 1);
      throw err;
    }
  }

  releaseWork(entry) {
    if (!entry) return;
    entry.activeWork = Math.max(0, entry.activeWork - 1);
    entry.lastUsedAt = Date.now();
  }

  registerTaskAccount(taskId, accountId) {
    const cleanTask = String(taskId || '').trim();
    if (!cleanTask) return;
    this._taskAccounts.set(cleanTask, sanitizeAccountId(accountId));
  }

  async setDelegateTab(taskId, info) {
    const cleanTask = String(taskId || '').trim();
    if (!cleanTask || !info || !info.page) return;
    const prev = this.delegateTabs.get(cleanTask);
    if (prev && prev.page !== info.page && !prev.page.isClosed()) {
      await prev.page.close().catch(() => {});
    }
    const stamped = { ...info, lastUsedAt: Date.now() };
    this.delegateTabs.set(cleanTask, stamped);
    this._taskAccounts.set(cleanTask, stamped.accountId);

    // Enforce MAX_DELEGATE_TABS_PER_ACCOUNT by evicting the oldest live tab for this account
    const acctTabs = [];
    for (const [k, v] of this.delegateTabs.entries()) {
      if (v.accountId === stamped.accountId) {
        if (v.page.isClosed()) {
          this.delegateTabs.delete(k);
        } else {
          acctTabs.push([k, v]);
        }
      }
    }
    if (acctTabs.length > MAX_DELEGATE_TABS_PER_ACCOUNT) {
      acctTabs.sort((a, b) => Number(a[1].lastUsedAt || 0) - Number(b[1].lastUsedAt || 0));
      const excess = acctTabs.length - MAX_DELEGATE_TABS_PER_ACCOUNT;
      for (let i = 0; i < excess; i += 1) {
        const [evictKey, evictInfo] = acctTabs[i];
        if (evictKey === cleanTask) continue;
        this.delegateTabs.delete(evictKey);
        this._taskAccounts.delete(evictKey);
        await evictInfo.page.close().catch(() => {});
      }
    }
  }

  resolveDelegateTabAccount(taskId = '', url = '', fallback = 'acct-1') {
    const cleanTask = String(taskId || '').trim();
    const cleanUrl = String(url || '').trim();
    if (cleanTask && this.delegateTabs.has(cleanTask)) {
      return this.delegateTabs.get(cleanTask).accountId;
    }
    if (cleanTask && this._taskAccounts.has(cleanTask)) {
      return this._taskAccounts.get(cleanTask);
    }
    if (cleanUrl) {
      for (const info of this.delegateTabs.values()) {
        if (info.url === cleanUrl) return info.accountId;
      }
    }
    return sanitizeAccountId(fallback || 'acct-1');
  }

  async closeAccount(accountId) {
    const key = sanitizeAccountId(accountId);
    for (const [tabKey, info] of this.delegateTabs.entries()) {
      if (info.accountId === key) {
        this.delegateTabs.delete(tabKey);
        this._taskAccounts.delete(tabKey);
        await info.page.close().catch(() => {});
      }
    }
    for (const [taskKey, acct] of this._taskAccounts.entries()) {
      if (acct === key) this._taskAccounts.delete(taskKey);
    }
    const entry = this._pool.get(key);
    this._pool.delete(key);
    if (!entry) return { ok: true, closed: false, accountId: key };
    await entry.context.close().catch(() => {});
    return { ok: true, closed: true, accountId: key };
  }

  async closeDelegateTab(taskId = '', url = '') {
    const cleanTask = String(taskId || '').trim();
    const cleanUrl = String(url || '').trim();
    let closed = false;
    for (const [tabKey, info] of this.delegateTabs.entries()) {
      if ((cleanTask && tabKey === cleanTask) || (cleanUrl && info.url === cleanUrl)) {
        this.delegateTabs.delete(tabKey);
        this._taskAccounts.delete(tabKey);
        await info.page.close().catch(() => {});
        closed = true;
      }
    }
    if (cleanTask) this._taskAccounts.delete(cleanTask);
    return { ok: true, closed };
  }

  async _evictIdle() {
    const now = Date.now();
    for (const [key, entry] of this._pool.entries()) {
      if (entry.activeWork > 0) continue;
      if (this._isAccountPinned(key)) continue;
      const hasLiveDelegate = Array.from(this.delegateTabs.values()).some((t) => t.accountId === key);
      if (hasLiveDelegate) continue;
      if (now - entry.lastUsedAt >= IDLE_TTL_MS) {
        this._pool.delete(key);
        await entry.context.close().catch(() => {});
      }
    }
  }

  async closeAll() {
    this._closing = true;
    clearInterval(this._sweeper);
    const launching = Array.from(this._launching.values());
    if (launching.length > 0) {
      await Promise.race([
        Promise.allSettled(launching),
        new Promise((resolve) => setTimeout(resolve, 3500)),
      ]);
    }
    for (const info of this.delegateTabs.values()) {
      await info.page.close().catch(() => {});
    }
    this.delegateTabs.clear();
    this._taskAccounts.clear();
    const entries = Array.from(this._pool.values());
    this._pool.clear();
    await Promise.allSettled(entries.map((e) => e.context.close().catch(() => {})));
  }
}
