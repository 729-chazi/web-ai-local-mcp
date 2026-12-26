#!/usr/bin/env node
/**
 * Isolated headless Chrome CDP page screenshot + console/network error collector.
 *
 * Security & Resource Guarantees:
 * - Uses caller-managed ephemeral user-data-dir and output PNG path (never touches user browser profiles).
 * - Adds --use-mock-keychain on macOS so Chrome never touches login Keychain.
 * - Enables CDP Fetch.enable to re-validate every request/redirect/subresource URL and resolved IP,
 *   blocking private/CGNAT/link-local/metadata IPs and blocking public-to-loopback SSRF transitions.
 * - Writes PNG directly to outPngPath and emits only tiny metadata JSON on stdout.
 *
 * Usage: node capture-web-page.mjs <url> <outPngPath> <userDataDir> [width] [height] [waitMs] [fullPage] [allowLoopback]
 */

import { spawn } from 'node:child_process';
import dns from 'node:dns/promises';
import fs from 'node:fs';
import net from 'node:net';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const CHROME_CANDIDATES = [
  process.env.MCP_CHROME_PATH,
  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
  '/Applications/Chromium.app/Contents/MacOS/Chromium',
  '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
].filter(Boolean);

function findChrome() {
  for (const p of CHROME_CANDIDATES) {
    try {
      if (fs.existsSync(p)) return p;
    } catch {}
  }
  return null;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function isIpv4Disallowed(ip, allowLoopback) {
  const parts = ip.split('.').map((n) => parseInt(n, 10));
  if (parts.length !== 4 || parts.some((n) => Number.isNaN(n) || n < 0 || n > 255)) return true;
  const [a, b] = parts;
  if (a === 127) return !allowLoopback;
  if (a === 0 || a === 10) return true;
  if (a === 100 && b >= 64 && b <= 127) return true; // CGNAT 100.64.0.0/10
  if (a === 169 && b === 254) return true;           // Link-local / cloud metadata
  if (a === 172 && b >= 16 && b <= 31) return true;  // RFC1918
  if (a === 192 && b === 168) return true;           // RFC1918
  if (a >= 224) return true;                         // Multicast / reserved
  return false;
}

function parseIpv6Groups(ip) {
  let raw = String(ip || '').trim().toLowerCase().replace(/^\[|\]$/g, '');
  const zoneIdx = raw.indexOf('%');
  if (zoneIdx >= 0) raw = raw.slice(0, zoneIdx);
  if (net.isIP(raw) !== 6) return null;

  // Handle embedded IPv4 dotted-quad suffix (e.g. ::ffff:169.254.169.254)
  const lastColon = raw.lastIndexOf(':');
  if (lastColon >= 0 && raw.slice(lastColon + 1).includes('.')) {
    const v4Part = raw.slice(lastColon + 1);
    const octets = v4Part.split('.').map((n) => parseInt(n, 10));
    if (octets.length !== 4 || octets.some((n) => Number.isNaN(n) || n < 0 || n > 255)) {
      return null;
    }
    const hi = ((octets[0] << 8) | octets[1]).toString(16);
    const lo = ((octets[2] << 8) | octets[3]).toString(16);
    raw = `${raw.slice(0, lastColon)}:${hi}:${lo}`;
  }

  const halves = raw.split('::');
  if (halves.length > 2) return null;
  const left = halves[0] ? halves[0].split(':').filter(Boolean) : [];
  const right = halves.length === 2 && halves[1] ? halves[1].split(':').filter(Boolean) : [];
  const missing = 8 - (left.length + right.length);
  if (halves.length === 1 && missing !== 0) return null;
  if (halves.length === 2 && missing < 1) return null;

  const full = [...left, ...Array(Math.max(0, missing)).fill('0'), ...right];
  if (full.length !== 8) return null;
  const groups = full.map((g) => parseInt(g, 16));
  if (groups.some((n) => Number.isNaN(n) || n < 0 || n > 0xffff)) return null;
  return groups;
}

export function isIpDisallowed(addr, allowLoopback) {
  let clean = String(addr || '').trim().toLowerCase().replace(/^\[|\]$/g, '');
  const zoneIdx = clean.indexOf('%');
  if (zoneIdx >= 0) clean = clean.slice(0, zoneIdx);
  if (!clean) return true;
  const v = net.isIP(clean);
  if (v === 4) return isIpv4Disallowed(clean, allowLoopback);
  if (v === 6) {
    const g = parseIpv6Groups(clean);
    if (!g) return true;
    const isAllZeroPrefix6 = g[0] === 0 && g[1] === 0 && g[2] === 0 && g[3] === 0 && g[4] === 0 && g[5] === 0;
    // Unspecified ::
    if (isAllZeroPrefix6 && g[6] === 0 && g[7] === 0) return true;
    // Loopback ::1
    if (isAllZeroPrefix6 && g[6] === 0 && g[7] === 1) return !allowLoopback;
    // Deprecated IPv4-compatible ::/96
    if (isAllZeroPrefix6) return true;
    // IPv4-mapped IPv6 ::ffff:0:0/96 (covers both ::ffff:169.254.169.254 and hex ::ffff:a9fe:a9fe)
    if (g[0] === 0 && g[1] === 0 && g[2] === 0 && g[3] === 0 && g[4] === 0 && g[5] === 0xffff) {
      const mapped = `${(g[6] >> 8) & 0xff}.${g[6] & 0xff}.${(g[7] >> 8) & 0xff}.${g[7] & 0xff}`;
      return isIpv4Disallowed(mapped, allowLoopback);
    }
    // IPv4-translated ::ffff:0:0:0/96
    if (g[0] === 0 && g[1] === 0 && g[2] === 0 && g[3] === 0 && g[4] === 0xffff && g[5] === 0) return true;
    // NAT64 well-known 64:ff9b::/96 and local 64:ff9b:1::/48
    if (g[0] === 0x0064 && g[1] === 0xff9b && ((g[2] === 0 && g[3] === 0 && g[4] === 0 && g[5] === 0) || g[2] === 0x0001)) {
      return true;
    }
    // 6to4 2002::/16
    if (g[0] === 0x2002) return true;
    // Teredo 2001:0000::/32 and Documentation 2001:db8::/32
    if (g[0] === 0x2001 && (g[1] === 0x0000 || g[1] === 0x0db8)) return true;
    // Unique local fc00::/7, link-local fe80::/10, deprecated site-local fec0::/10, multicast ff00::/8
    if ((g[0] & 0xfe00) === 0xfc00) return true;
    if ((g[0] & 0xffc0) === 0xfe80) return true;
    if ((g[0] & 0xffc0) === 0xfec0) return true;
    if ((g[0] & 0xff00) === 0xff00) return true;
    return false;
  }
  return true;
}

const dnsCache = new Map();

export async function isRequestUrlAllowed(reqUrl, allowLoopback) {
  let parsed;
  try {
    parsed = new URL(reqUrl);
  } catch {
    return false;
  }
  const scheme = parsed.protocol.toLowerCase();
  if (scheme === 'data:' || scheme === 'blob:' || scheme === 'about:') return true;
  if (scheme !== 'http:' && scheme !== 'https:') return false;
  if (parsed.username || parsed.password) return false;

  const host = (parsed.hostname || '').trim().toLowerCase().replace(/^\[|\]$/g, '');
  if (!host) return false;
  if (host === 'localhost' || host === '127.0.0.1' || host === '::1') {
    return allowLoopback;
  }
  if (net.isIP(host)) {
    return !isIpDisallowed(host, allowLoopback);
  }
  const cacheKey = `${host}|${allowLoopback ? '1' : '0'}`;
  if (dnsCache.has(cacheKey)) return dnsCache.get(cacheKey);
  try {
    const records = await dns.lookup(host, { all: true });
    if (!records || records.length === 0) {
      dnsCache.set(cacheKey, false);
      return false;
    }
    const ok = records.every((r) => !isIpDisallowed(r.address, allowLoopback));
    dnsCache.set(cacheKey, ok);
    return ok;
  } catch {
    dnsCache.set(cacheKey, false);
    return false;
  }
}

async function waitForDevToolsPort(userDataDir, timeoutMs) {
  const portFile = path.join(userDataDir, 'DevToolsActivePort');
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      if (fs.existsSync(portFile)) {
        const lines = fs.readFileSync(portFile, 'utf8').trim().split(/\r?\n/);
        const port = parseInt(lines[0], 10);
        if (port > 0 && port < 65536) return port;
      }
    } catch {}
    await sleep(100);
  }
  throw new Error('Timed out waiting for headless Chrome DevToolsActivePort');
}

async function fetchPageWsUrl(port, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(`http://127.0.0.1:${port}/json/list`);
      if (res.ok) {
        const list = await res.json();
        const page = list.find((t) => t.type === 'page' && t.webSocketDebuggerUrl);
        if (page) return page.webSocketDebuggerUrl;
      }
    } catch {}
    await sleep(100);
  }
  throw new Error('Timed out waiting for CDP page target');
}

export function createCdpClient(wsUrl, connectTimeoutMs = 10000) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    let nextId = 1;
    let opened = false;
    const pending = new Map();
    const listeners = new Map();

    const failAllPending = (err) => {
      for (const { rej, timer } of pending.values()) {
        clearTimeout(timer);
        rej(err);
      }
      pending.clear();
    };

    const connectTimer = setTimeout(() => {
      if (!opened) {
        try { ws.close(); } catch {}
        reject(new Error('CDP WebSocket connect timeout'));
      }
    }, connectTimeoutMs);

    ws.addEventListener('open', () => {
      opened = true;
      clearTimeout(connectTimer);
      resolve({
        send(method, params = {}, timeoutMs = 15000) {
          if (ws.readyState !== WebSocket.OPEN) {
            return Promise.reject(new Error('CDP WebSocket is not open'));
          }
          const id = nextId++;
          return new Promise((res, rej) => {
            const timer = setTimeout(() => {
              pending.delete(id);
              rej(new Error(`CDP method timeout: ${method}`));
            }, timeoutMs);
            pending.set(id, { res, rej, timer });
            try {
              ws.send(JSON.stringify({ id, method, params }));
            } catch (sendErr) {
              clearTimeout(timer);
              pending.delete(id);
              rej(sendErr);
            }
          });
        },
        on(event, fn) {
          if (!listeners.has(event)) listeners.set(event, []);
          listeners.get(event).push(fn);
        },
        close() {
          failAllPending(new Error('CDP WebSocket closed'));
          try { ws.close(); } catch {}
        },
      });
    });

    ws.addEventListener('message', (ev) => {
      try {
        const msg = JSON.parse(String(ev.data));
        if (msg.id && pending.has(msg.id)) {
          const { res, rej, timer } = pending.get(msg.id);
          clearTimeout(timer);
          pending.delete(msg.id);
          if (msg.error) rej(new Error(msg.error.message || JSON.stringify(msg.error)));
          else res(msg.result);
        } else if (msg.method && listeners.has(msg.method)) {
          for (const fn of listeners.get(msg.method)) {
            try { fn(msg.params || {}); } catch {}
          }
        }
      } catch {}
    });

    ws.addEventListener('close', () => {
      clearTimeout(connectTimer);
      const err = new Error('CDP WebSocket closed');
      if (!opened) reject(err);
      failAllPending(err);
    });

    ws.addEventListener('error', (err) => {
      clearTimeout(connectTimer);
      const wrapped = new Error('CDP WebSocket error: ' + (err?.message || 'connection failed'));
      if (!opened) {
        try { ws.close(); } catch {}
        reject(wrapped);
      }
      failAllPending(wrapped);
    });
  });
}

async function main() {
  const targetUrl = process.argv[2] || '';
  const outPngPath = process.argv[3] || '';
  const userDataDir = process.argv[4] || '';
  const width = Math.max(320, Math.min(2560, parseInt(process.argv[5] || '1280', 10) || 1280));
  const height = Math.max(320, Math.min(2560, parseInt(process.argv[6] || '800', 10) || 800));
  const waitMs = Math.max(0, Math.min(8000, parseInt(process.argv[7] || '800', 10) || 800));
  const fullPage = process.argv[8] === '1';
  const allowLoopback = process.argv[9] === '1';

  if (!targetUrl || !outPngPath || !userDataDir) {
    process.stdout.write(JSON.stringify({ ok: false, error: 'missing_required_args' }));
    process.exit(1);
  }

  const chromeBin = findChrome();
  if (!chromeBin) {
    process.stdout.write(JSON.stringify({ ok: false, error: 'chrome_not_found' }));
    process.exit(1);
  }

  let proc = null;
  let cdp = null;

  try {
    proc = spawn(
      chromeBin,
      [
        '--headless=new',
        '--disable-gpu',
        '--no-first-run',
        '--no-default-browser-check',
        '--disable-background-networking',
        '--disable-extensions',
        '--use-mock-keychain',
        '--mute-audio',
        '--remote-debugging-port=0',
        `--user-data-dir=${userDataDir}`,
        `--window-size=${width},${height}`,
        'about:blank',
      ],
      { stdio: ['ignore', 'ignore', 'ignore'] }
    );

    const port = await waitForDevToolsPort(userDataDir, 8000);
    const wsUrl = await fetchPageWsUrl(port, 5000);
    cdp = await createCdpClient(wsUrl);

    const consoleErrors = [];
    const networkErrors = [];

    // Re-validate every request, redirect, and subresource via CDP Fetch
    cdp.on('Fetch.requestPaused', async (params) => {
      const reqId = params.requestId;
      const reqUrl = params.request?.url || '';
      try {
        const allowed = await isRequestUrlAllowed(reqUrl, allowLoopback);
        if (allowed) {
          await cdp.send('Fetch.continueRequest', { requestId: reqId });
        } else {
          if (networkErrors.length < 20) {
            networkErrors.push(`BLOCKED_SSRF ${String(reqUrl).slice(0, 180)}`);
          }
          await cdp.send('Fetch.failRequest', { requestId: reqId, errorReason: 'AccessDenied' });
        }
      } catch {}
    });

    cdp.on('Runtime.consoleAPICalled', (params) => {
      if (params.type === 'error' || params.type === 'assert') {
        const text = (params.args || [])
          .map((a) => a.value ?? a.description ?? a.type ?? '')
          .join(' ')
          .trim();
        if (text && consoleErrors.length < 20) consoleErrors.push(text.slice(0, 300));
      }
    });

    cdp.on('Runtime.exceptionThrown', (params) => {
      const ex = params.exceptionDetails || {};
      const text = (ex.exception?.description || ex.text || 'Uncaught exception').trim();
      if (text && consoleErrors.length < 20) consoleErrors.push(text.slice(0, 300));
    });

    cdp.on('Network.responseReceived', (params) => {
      const resp = params.response || {};
      if (typeof resp.status === 'number' && resp.status >= 400 && networkErrors.length < 20) {
        networkErrors.push(`${resp.status} ${String(resp.url || '').slice(0, 200)}`);
      }
    });

    cdp.on('Network.loadingFailed', (params) => {
      if (!params.canceled && networkErrors.length < 20) {
        networkErrors.push(`FAILED ${String(params.errorText || 'unknown')}`);
      }
    });

    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    await cdp.send('Network.enable');
    await cdp.send('Fetch.enable', { patterns: [{ urlPattern: '*' }] });
    await cdp.send('Emulation.setDeviceMetricsOverride', {
      width,
      height,
      deviceScaleFactor: 1,
      mobile: false,
    });

    const loadPromise = new Promise((resolve) => {
      let settled = false;
      let loadTimer = null;
      const done = () => {
        if (!settled) {
          settled = true;
          if (loadTimer !== null) clearTimeout(loadTimer);
          resolve();
        }
      };
      cdp.on('Page.loadEventFired', done);
      loadTimer = setTimeout(done, 12000);
    });

    const nav = await cdp.send('Page.navigate', { url: targetUrl });
    if (nav && nav.errorText) {
      throw new Error(`Navigation failed: ${nav.errorText}`);
    }
    await loadPromise;
    if (waitMs > 0) await sleep(waitMs);

    const evalRes = await cdp.send('Runtime.evaluate', {
      expression: 'JSON.stringify({ title: document.title || "", url: location.href || "" })',
      returnByValue: true,
    });
    let pageMeta = { title: '', url: targetUrl };
    try {
      pageMeta = JSON.parse(evalRes?.result?.value || '{}');
    } catch {}

    const shot = await cdp.send('Page.captureScreenshot', {
      format: 'png',
      captureBeyondViewport: fullPage,
    });
    const pngBuf = Buffer.from(shot.data || '', 'base64');
    fs.writeFileSync(outPngPath, pngBuf);

    process.stdout.write(
      JSON.stringify({
        ok: true,
        title: String(pageMeta.title || ''),
        final_url: String(pageMeta.url || targetUrl),
        width,
        height,
        png_bytes: pngBuf.length,
        console_errors: consoleErrors,
        network_errors: networkErrors,
      })
    );
  } catch (err) {
    process.stdout.write(JSON.stringify({ ok: false, error: String(err?.message || err) }));
    process.exitCode = 1;
  } finally {
    if (cdp) cdp.close();
    if (proc && !proc.killed) {
      try { proc.kill('SIGKILL'); } catch {}
    }
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main();
}
