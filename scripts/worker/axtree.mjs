/**
 * CDP Accessibility Tree (AXTree) semantic locator for high-churn UI controls.
 *
 * Used as a resilient fallback when CSS / data-test-id / custom-element selectors
 * break due to frontend refactors or Shadow DOM encapsulation. Every matched
 * backendDOMNodeId is still verified in live DOM (visibility, enabled state,
 * non-dialog/non-nav ancestor guard) before reporting or clicking.
 */

export const KNOWN_MODEL_RE =
  /(?:^|[^a-z0-9])(?:fast|thinking|pro|flash|ultra|gemini|2\.5|3\.0|3\.1|4\.0)(?:$|[^a-z0-9])|(?:快速|思考|推理|模型)/i;

export const FORBIDDEN_PICKER_RE =
  /(?:send|stop|upload|attach|settings|sign\s*out|delete|share|new\s*chat|rename|pin|help|feedback|upgrade|subscribe|account|profile|conversation|more\s*options|发送|停止|上传|附件|设置|退出|删除|分享|新对话|重命名|帮助|反馈|升级|订阅|账号|账户|更多|选项)/i;

const EXPLICIT_PICKER_NAME_RE =
  /(?:model\s*picker|mode\s*switcher|switch\s*model|select\s*model|切换模型|选择模型|模式切换)/i;

const STOP_BTN_NAME_RE =
  /(?:^|[\s_-])stop(?:\s+(?:generating|generation|response|reply|streaming|answer))?(?:$|[\s_-])|停止(?:生成|回复|响应|输出)?|终止(?:生成|回复)?/i;

const STOP_BTN_EXCLUDE_RE =
  /(?:stop\s+sharing|don['’]t\s+stop|non[- ]?stop|bus\s+stop|one[- ]?stop|停止共享|停止分享)/i;

const FORBIDDEN_ANCESTOR_ROLES = new Set([
  'navigation',
  'dialog',
  'alertdialog',
  'complementary',
  'article',
]);

const PICKER_ROLES = new Set(['button', 'combobox', 'menuitem']);

export function axRole(node) {
  return String(node?.role?.value || '').trim().toLowerCase();
}

export function axName(node) {
  return String(node?.name?.value || '').replace(/\s+/g, ' ').trim();
}

export function axProp(node, propName) {
  const props = Array.isArray(node?.properties) ? node.properties : [];
  for (const p of props) {
    if (p && p.name === propName) {
      return p.value ? p.value.value : undefined;
    }
  }
  return undefined;
}

export function isAxNodeDisabledOrIgnored(node) {
  if (!node || node.ignored) return true;
  if (!Number.isInteger(node.backendDOMNodeId) || node.backendDOMNodeId <= 0) return true;
  if (axProp(node, 'disabled') === true) return true;
  if (axProp(node, 'hidden') === true) return true;
  return false;
}

function buildNodeMap(nodes) {
  const byId = new Map();
  for (const n of nodes) {
    if (n && n.nodeId != null) byId.set(String(n.nodeId), n);
  }
  return byId;
}

function hasForbiddenAncestor(node, byId) {
  let cur = node;
  let hops = 0;
  while (cur && cur.parentId != null && hops < 48) {
    const parent = byId.get(String(cur.parentId));
    if (!parent) break;
    if (FORBIDDEN_ANCESTOR_ROLES.has(axRole(parent))) return true;
    cur = parent;
    hops += 1;
  }
  return false;
}

function matchesTargetBase(name, targetBaseModel) {
  const t = String(targetBaseModel || '').replace(/\s+/g, ' ').trim();
  if (!name || !t) return false;
  if (/^[a-z0-9._+-]+$/i.test(t)) {
    const esc = t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    return new RegExp('(?:^|[^a-z0-9])' + esc + '(?:$|[^a-z0-9])', 'i').test(name);
  }
  return name.toLowerCase().includes(t.toLowerCase());
}

/**
 * Pure AXTree matcher for a live stop-generating button.
 */
export function findAxStopButton(nodes) {
  if (!Array.isArray(nodes) || !nodes.length) return null;
  const byId = buildNodeMap(nodes);
  for (const node of nodes) {
    if (isAxNodeDisabledOrIgnored(node)) continue;
    const role = axRole(node);
    if (role !== 'button') continue;
    const name = axName(node);
    if (!name || name.length > 64) continue;
    if (STOP_BTN_EXCLUDE_RE.test(name)) continue;
    if (!STOP_BTN_NAME_RE.test(name)) continue;
    if (hasForbiddenAncestor(node, byId)) continue;
    return {
      backendDOMNodeId: node.backendDOMNodeId,
      name,
      role,
    };
  }
  return null;
}

/**
 * Pure AXTree matcher for a model/mode picker button.
 */
export function findAxModelPicker(nodes, { targetBaseModel = '' } = {}) {
  if (!Array.isArray(nodes) || !nodes.length) return null;
  const byId = buildNodeMap(nodes);
  let fallbackCandidate = null;
  for (const node of nodes) {
    if (isAxNodeDisabledOrIgnored(node)) continue;
    const role = axRole(node);
    if (!PICKER_ROLES.has(role)) continue;
    const name = axName(node);
    if (!name || name.length > 64) continue;
    if (FORBIDDEN_PICKER_RE.test(name)) continue;
    if (hasForbiddenAncestor(node, byId)) continue;

    const hasPopup = Boolean(axProp(node, 'hasPopup'));
    const hasExpanded = axProp(node, 'expanded') !== undefined;
    const isExplicitName = EXPLICIT_PICKER_NAME_RE.test(name);
    if (!hasPopup && !hasExpanded && !isExplicitName) continue;

    const matchesKnown = KNOWN_MODEL_RE.test(name) || matchesTargetBase(name, targetBaseModel);
    if (isExplicitName) {
      return { backendDOMNodeId: node.backendDOMNodeId, name, role };
    }
    if (matchesKnown && !fallbackCandidate) {
      fallbackCandidate = { backendDOMNodeId: node.backendDOMNodeId, name, role };
    }
  }
  return fallbackCandidate;
}

export async function getAxTreeNodes(cdp, timeoutMs = 4000) {
  if (!cdp || typeof cdp.send !== 'function') return [];
  try {
    const res = await cdp.send('Accessibility.getFullAXTree', {}, timeoutMs);
    return Array.isArray(res?.nodes) ? res.nodes : [];
  } catch {
    return [];
  }
}

const INSPECT_DOM_NODE_FN = `function(doClick) {
  const el = this;
  if (!el || typeof el.getBoundingClientRect !== 'function') {
    return { visible: false, clicked: false, label: '', reason: 'not_element' };
  }
  const r = el.getBoundingClientRect();
  if (!(r.width > 0 && r.height > 0)) {
    return { visible: false, clicked: false, label: '', reason: 'zero_rect' };
  }
  if (typeof getComputedStyle === 'function') {
    try {
      const st = getComputedStyle(el);
      if (st && (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0')) {
        return { visible: false, clicked: false, label: '', reason: 'hidden_style' };
      }
    } catch {}
  }
  if (el.disabled || el.getAttribute('aria-disabled') === 'true') {
    return { visible: false, clicked: false, label: '', reason: 'disabled' };
  }
  const forbiddenClosest =
    'model-response, user-query, bard-sidenav, side-navigation-v2, mat-sidenav, nav, aside, mat-dialog-container, [role="dialog"]';
  let cur = el;
  let hops = 0;
  while (cur && hops < 40) {
    if (cur.matches && cur.matches(forbiddenClosest)) {
      return { visible: false, clicked: false, label: '', reason: 'forbidden_ancestor' };
    }
    if (cur.parentElement) {
      cur = cur.parentElement;
    } else if (cur.getRootNode && cur.getRootNode() && cur.getRootNode().host) {
      cur = cur.getRootNode().host;
    } else {
      break;
    }
    hops += 1;
  }
  const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
  const aria = String(el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
  const label = (text && aria && !text.toLowerCase().includes(aria.toLowerCase()))
    ? (text + ' ' + aria).trim()
    : (text || aria);
  if (doClick) {
    if (typeof el.click !== 'function') {
      return { visible: true, clicked: false, label, reason: 'not_clickable' };
    }
    el.click();
    return { visible: true, clicked: true, label, reason: 'ok' };
  }
  return { visible: true, clicked: false, label, reason: 'ok' };
}`;

async function runOnBackendNode(cdp, backendDOMNodeId, doClick, timeoutMs = 4000) {
  if (!cdp || typeof cdp.send !== 'function' || !Number.isInteger(backendDOMNodeId)) {
    return { visible: false, clicked: false, label: '', reason: 'invalid_args' };
  }
  let objectId = '';
  try {
    const resolved = await cdp.send(
      'DOM.resolveNode',
      { backendNodeId: backendDOMNodeId },
      timeoutMs,
    );
    objectId = String(resolved?.object?.objectId || '');
    if (!objectId) {
      return { visible: false, clicked: false, label: '', reason: 'resolve_empty' };
    }
    const callRes = await cdp.send(
      'Runtime.callFunctionOn',
      {
        objectId,
        functionDeclaration: INSPECT_DOM_NODE_FN,
        arguments: [{ value: Boolean(doClick) }],
        returnByValue: true,
      },
      timeoutMs,
    );
    if (callRes?.exceptionDetails || !callRes?.result?.value) {
      return { visible: false, clicked: false, label: '', reason: 'call_failed' };
    }
    return callRes.result.value;
  } catch {
    return { visible: false, clicked: false, label: '', reason: 'cdp_error' };
  } finally {
    if (objectId) {
      cdp.send('Runtime.releaseObject', { objectId }, 1500).catch(() => {});
    }
  }
}

export async function inspectAxBackendNode(cdp, backendDOMNodeId, timeoutMs = 4000) {
  return runOnBackendNode(cdp, backendDOMNodeId, false, timeoutMs);
}

export async function clickAxBackendNode(cdp, backendDOMNodeId, timeoutMs = 4000) {
  return runOnBackendNode(cdp, backendDOMNodeId, true, timeoutMs);
}

export async function isAxStopVisible(cdp, timeoutMs = 3000) {
  const nodes = await getAxTreeNodes(cdp, timeoutMs);
  const candidate = findAxStopButton(nodes);
  if (!candidate) return false;
  const check = await inspectAxBackendNode(cdp, candidate.backendDOMNodeId, timeoutMs);
  return Boolean(check && check.visible);
}

export async function openModelPickerViaAxTree(
  cdp,
  { targetBaseModel = '', matchesLabelFn = null, timeoutMs = 4000 } = {},
) {
  const nodes = await getAxTreeNodes(cdp, timeoutMs);
  const candidate = findAxModelPicker(nodes, { targetBaseModel });
  if (!candidate) return { status: 'no_picker', label: '', via: 'axtree' };

  const inspected = await inspectAxBackendNode(cdp, candidate.backendDOMNodeId, timeoutMs);
  if (!inspected || !inspected.visible) {
    return { status: 'no_picker', label: '', via: 'axtree' };
  }
  const label = (inspected.label || candidate.name || '').trim();
  if (typeof matchesLabelFn === 'function' && matchesLabelFn(label)) {
    return { status: 'already_locked', label, via: 'axtree' };
  }
  const clicked = await clickAxBackendNode(cdp, candidate.backendDOMNodeId, timeoutMs);
  if (!clicked || !clicked.clicked) {
    return { status: 'no_picker', label, via: 'axtree' };
  }
  return { status: 'opened', label: clicked.label || label, via: 'axtree' };
}

export async function verifyModelPickerViaAxTree(
  cdp,
  { targetBaseModel = '', timeoutMs = 4000 } = {},
) {
  const nodes = await getAxTreeNodes(cdp, timeoutMs);
  const candidate = findAxModelPicker(nodes, { targetBaseModel });
  if (!candidate) return null;
  const inspected = await inspectAxBackendNode(cdp, candidate.backendDOMNodeId, timeoutMs);
  if (!inspected || !inspected.visible) return null;
  return { label: (inspected.label || candidate.name || '').trim(), via: 'axtree' };
}
