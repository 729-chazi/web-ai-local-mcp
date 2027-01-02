#!/usr/bin/env node
/**
 * Playwright-native NDJSON stdin/stdout worker for web-ai-local-mcp v3.0.
 *
 * Implements the exact 9-command RPC protocol expected by `headless_resume.py`
 * (`shutdown`, `close_account`, `aistudio_web`, `aistudio_followup`,
 * `aistudio_close`, `close_delegate_tab`, `dispatch`, `resume`, `delete_chat`)
 * while replacing 6,159 lines of raw CDP + CSS polling with modular Playwright code.
 */

import readline from 'node:readline';
import { BrowserPool, sanitizeAccountId } from './browser-pool.mjs';
import {
  APP_MENTION_NAME,
  deleteGeminiChat,
  dispatchDelegateTask,
  performResume,
} from './gemini-pw.mjs';
import { AiStudioSessionManager } from './aistudio-pw.mjs';

const aistudio = new AiStudioSessionManager();
const pool = new BrowserPool({
  executablePath: process.env.MCP_HEADLESS_CHROME_BIN || '',
  profileRoot: process.env.MCP_WATCHER_PROFILES_DIR || undefined,
  headless: process.env.MCP_PLAYWRIGHT_HEADED !== '1',
  isAccountPinned: (acctId) => aistudio.hasActiveSessionForAccount(acctId),
});

let exiting = false;

function respond(obj) {
  if (!process.stdout.writable) return;
  try {
    process.stdout.write(JSON.stringify(obj) + '\n');
  } catch (err) {
    if (err?.code === 'EPIPE') gracefulExit(0);
  }
}

process.stdout.on('error', (err) => {
  if (err?.code === 'EPIPE') gracefulExit(0);
});

async function gracefulExit(code = 0) {
  if (exiting) return;
  exiting = true;
  try {
    await pool.waitAllQueues(6000);
    await aistudio.closeAll();
    await pool.closeAll();
  } catch {
    // ignore cleanup errors on shutdown
  }
  process.exit(code);
}

process.on('SIGTERM', () => { gracefulExit(0); });
process.on('SIGINT', () => { gracefulExit(0); });

async function handleRequest(req) {
  const id = String(req.id || '');
  const cmd = String(req.cmd || '');
  try {
    if (cmd === 'shutdown') {
      if (exiting) {
        respond({ id, ok: true, reason: 'shutting_down', engine: 'playwright' });
        return;
      }
      exiting = true;
      await pool.waitAllQueues(6000);
      await aistudio.closeAll();
      await pool.closeAll();
      respond({ id, ok: true, reason: 'shutdown', engine: 'playwright' });
      process.exit(0);
    }

    if (cmd === 'close_account') {
      const acctId = sanitizeAccountId(req.account_id || 'acct-1');
      await aistudio.closeAccountSessions(acctId);
      const res = await pool.closeAccount(acctId);
      respond({ id, ...res });
      return;
    }

    if (cmd === 'aistudio_web') {
      const acctId = sanitizeAccountId(req.account_id || 'acct-1');
      const res = await aistudio.runWeb(pool, {
        promptText: String(req.prompt_text || ''),
        attachments: Array.isArray(req.attachments) ? req.attachments : [],
        accountId: acctId,
        model: String(req.model || 'Pro'),
        thinking: String(req.thinking || 'high'),
        timeoutMs: Number(req.timeout_ms || 180_000),
        keepSession: Boolean(req.keep_session),
        baseUrl: req.base_url ? String(req.base_url) : undefined,
      });
      respond({ id, ...res });
      return;
    }

    if (cmd === 'aistudio_followup') {
      const res = await aistudio.followup(pool, {
        sessionId: String(req.session_id || ''),
        promptText: String(req.prompt_text || ''),
        timeoutMs: Number(req.timeout_ms || 180_000),
        attachments: Array.isArray(req.attachments) ? req.attachments : [],
      });
      respond({ id, ...res });
      return;
    }

    if (cmd === 'aistudio_close') {
      const res = await aistudio.closeSession(String(req.session_id || ''));
      respond({ id, ...res });
      return;
    }

    if (cmd === 'close_delegate_tab') {
      const res = await pool.closeDelegateTab(String(req.task_id || ''), String(req.url || ''));
      respond({ id, ...res });
      return;
    }

    if (cmd === 'dispatch') {
      const acctId = sanitizeAccountId(req.account_id || 'acct-1');
      if (aistudio.hasActiveSessionForAccount(acctId)) {
        respond({ id, ok: false, reason: 'account_busy', error: 'Account busy with active AI Studio session', accountId: acctId });
        return;
      }
      const res = await dispatchDelegateTask(pool, {
        taskId: String(req.task_id || ''),
        promptText: String(req.prompt_text || ''),
        mention: req.mention === undefined ? APP_MENTION_NAME : String(req.mention),
        attachments: Array.isArray(req.attachments) ? req.attachments : [],
        accountId: acctId,
        lockModel: req.lock_model == null ? undefined : String(req.lock_model),
        baseUrl: req.base_url ? String(req.base_url) : undefined,
      });
      respond({ id, ...res });
      return;
    }

    if (cmd === 'resume') {
      const acctId = sanitizeAccountId(req.account_id || 'acct-1');
      const taskKey = String(req.delegate_task_id || '').trim();
      const ownsDelegateTab = Boolean(taskKey && pool.delegateTabs.get(taskKey)?.accountId === acctId);
      if (aistudio.hasActiveSessionForAccount(acctId) && !ownsDelegateTab) {
        respond({ id, ok: false, reason: 'account_busy', error: 'Account busy with active AI Studio session', accountId: acctId });
        return;
      }
      const res = await performResume(pool, {
        url: String(req.url || ''),
        accountId: acctId,
        pollMode: Boolean(req.poll_mode),
        lockModel: req.lock_model == null ? undefined : String(req.lock_model),
        delegateTaskId: taskKey,
        delegatePrompt: req.delegate_prompt ? String(req.delegate_prompt) : '',
        resumeAttemptId: String(req.resume_attempt_id || ''),
        observePending: (req.observe_pending && typeof req.observe_pending === 'object' && !Array.isArray(req.observe_pending))
          ? req.observe_pending
          : Boolean(req.observe_pending),
        lastFingerprint: String(req.last_fingerprint || ''),
        lastFingerprintHash: String(req.last_fingerprint_hash || ''),
      });
      respond({ id, ...res });
      return;
    }

    if (cmd === 'delete_chat') {
      const acctId = sanitizeAccountId(req.account_id || 'acct-1');
      if (aistudio.hasActiveSessionForAccount(acctId)) {
        respond({ id, ok: false, deleted: false, reason: 'account_busy', accountId: acctId });
        return;
      }
      const res = await deleteGeminiChat(pool, {
        url: String(req.url || ''),
        accountId: acctId,
      });
      respond({ id, ...res });
      return;
    }

    respond({ id, ok: false, reason: `unknown_cmd:${cmd}` });
  } catch (err) {
    const reason = (err?.code === 'login_in_progress' || err?.code === 'profile_locked') ? err.code : 'error';
    respond({ id, ok: false, reason, error: String(err?.message || err) });
  }
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', (line) => {
  const trimmed = line.trim();
  if (!trimmed) return;
  let req;
  try {
    req = JSON.parse(trimmed);
  } catch {
    respond({ id: '', ok: false, reason: 'invalid_json' });
    return;
  }
  const cmd = String(req.cmd || '');
  if (exiting) {
    respond({ id: String(req.id || ''), ok: false, reason: 'shutting_down' });
    return;
  }
  if (cmd === 'shutdown') {
    handleRequest(req);
    return;
  }
  let acctKey = '';
  if (cmd === 'aistudio_followup' || cmd === 'aistudio_close') {
    acctKey = aistudio.accountForSession(req.session_id);
    if (!acctKey) {
      handleRequest(req);
      return;
    }
  } else if (cmd === 'close_delegate_tab') {
    try {
      acctKey = pool.resolveDelegateTabAccount(req.task_id, req.url, req.account_id);
    } catch {
      handleRequest(req);
      return;
    }
  } else {
    try {
      acctKey = sanitizeAccountId(req.account_id || 'acct-1');
      if (cmd === 'dispatch' && req.task_id) {
        pool.registerTaskAccount(req.task_id, acctKey);
      }
    } catch {
      handleRequest(req);
      return;
    }
  }
  pool.enqueue(acctKey, () => handleRequest(req));
});

rl.on('close', () => {
  gracefulExit(0);
});
