"""Offline DOM replay regression suite & packaging metadata checks (Batch 1)."""

from __future__ import annotations

import json
import shutil
import subprocess
import tomllib
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "dom"
WORKER_PATH = REPO_ROOT / "scripts" / "headless-resume-worker.mjs"


class TestBatch1InfraAndDomReplay(unittest.TestCase):
    def test_pyproject_toml_covers_all_top_level_modules_and_packages(self):
        data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        project = data["project"]
        self.assertEqual(project["name"], "web-ai-local-mcp")
        self.assertEqual(project["scripts"]["web-ai-local-mcp"], "server:main")
        self.assertIn("mcp>=2.3.0", project["dependencies"])
        self.assertIn("pydantic-monty>=1.0.0", project["dependencies"])

        setuptools_cfg = data["tool"]["setuptools"]
        self.assertIn("mcp_server", setuptools_cfg["packages"])
        self.assertIn("orchestrator", setuptools_cfg["packages"])

        declared_modules = set(setuptools_cfg["py-modules"])
        actual_root_modules = {p.stem for p in REPO_ROOT.glob("*.py")}
        missing = actual_root_modules - declared_modules
        self.assertEqual(missing, set(), msg=f"Root .py modules missing from pyproject.toml: {sorted(missing)}")

    def test_ci_workflow_present_and_portable(self):
        ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
        self.assertTrue(ci_path.is_file())
        ci_text = ci_path.read_text(encoding="utf-8")
        self.assertIn("ubuntu-latest", ci_text)
        self.assertIn("python -m unittest discover -s tests -v", ci_text)
        self.assertIn("node --check", ci_text)
        self.assertNotIn("sandbox-exec", ci_text)

    @unittest.skipUnless(shutil.which("node"), "requires node")
    def test_dom_replay_aistudio_quota_and_permission_partial_salvage(self):
        fixture_path = FIXTURE_DIR / "aistudio_quota_with_partial.json"
        js_harness = f"""
import fs from 'node:fs';
const src = fs.readFileSync({json.dumps(str(WORKER_PATH))}, 'utf8');
const fixture = JSON.parse(fs.readFileSync({json.dumps(str(fixture_path))}, 'utf8'));

function extractFn(name) {{
  const rx = new RegExp(`(?:async\\\\s+)?function\\\\s+${{name}}\\\\s*\\\\(`);
  const m = rx.exec(src);
  if (!m) throw new Error('missing fn ' + name);
  const start = m.index;
  let i = src.indexOf('(', start);
  let pDepth = 0;
  for (; i < src.length; i++) {{
    if (src[i] === '(') pDepth++;
    else if (src[i] === ')') {{ pDepth--; if (pDepth === 0) break; }}
  }}
  i = src.indexOf('{{', i);
  let depth = 0, inStr = null, esc = false;
  for (; i < src.length; i++) {{
    const ch = src[i];
    if (inStr) {{
      if (esc) {{ esc = false; continue; }}
      if (ch === '\\\\') {{ esc = true; continue; }}
      if (ch === inStr) inStr = null;
      continue;
    }}
    if (ch === "'" || ch === '"' || ch === '`') {{ inStr = ch; continue; }}
    if (ch === '{{') depth++;
    else if (ch === '}}') {{ depth--; if (depth === 0) return src.slice(start, i + 1); }}
  }}
  throw new Error('unbalanced fn ' + name);
}}

const mod = await import('data:text/javascript;base64,' + Buffer.from(
  'const normalizeUiNoticeText = (s) => String(s || "").replace(/\\\\s+/g, " ").trim();\\n' +
  'const stripTrailingTurnUiMeta = normalizeUiNoticeText;\\n' +
  'const TURN_META_ONLY_RE = /^$/;\\n' +
  'const PURE_AISTUDIO_UI_ERROR_NOTICE_RE = /quota|limit|permission/i;\\n' +
  extractFn('hasRealModelTurnOutput') + '\\n' +
  extractFn('extractAistudioPartialReply') + '\\n' +
  'export {{ extractAistudioPartialReply }};\\n',
  'utf8'
).toString('base64'));

for (const c of fixture.cases) {{
  const got = mod.extractAistudioPartialReply(c.snap, c.preCount, c.extraNotice || '');
  if (c.expectNonEmpty && !got) throw new Error('expected non-empty for ' + c.name);
  if (!c.expectNonEmpty && got) throw new Error('expected empty for ' + c.name + ', got: ' + got);
  if (c.expectSubstring && !got.includes(c.expectSubstring)) {{
    throw new Error('missing substring for ' + c.name + ': ' + got);
  }}
}}
console.log('REPLAY_AISTUDIO_OK');
"""
        res = subprocess.run(
            ["node", "--input-type=module", "-e", js_harness],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr or res.stdout)
        self.assertIn("REPLAY_AISTUDIO_OK", res.stdout)

    @unittest.skipUnless(shutil.which("node"), "requires node")
    def test_dom_replay_gemini_lr26_nested_sidenav_and_blank_skeleton(self):
        lr26_html = (FIXTURE_DIR / "gemini_lr26_nested_sidenav.html").read_text(encoding="utf-8")
        blank_html = (FIXTURE_DIR / "gemini_blank_skeleton_shell.html").read_text(encoding="utf-8")
        worker_src = WORKER_PATH.read_text(encoding="utf-8")

        # 1. Verify lr26 nested <main><bard-sidenav> fixture matches worker's sidebar recognition guards
        self.assertIn("<main class=\"chat-app\">", lr26_html)
        self.assertIn("<bard-sidenav>", lr26_html)
        self.assertIn('data-test-id="side-nav-menu-button"', lr26_html)
        self.assertIn("el.closest('bard-sidenav, side-navigation-v2", worker_src)

        # 2. Replay waitForGeminiSettled against blank skeleton fixture state
        self.assertIn("+ 问问 Gemini", blank_html)
        self.assertNotIn("bard-sidenav", blank_html)
        self.assertNotIn("bard-mode-menu-button", blank_html)
        js_harness = f"""
import fs from 'node:fs';
const src = fs.readFileSync({json.dumps(str(WORKER_PATH))}, 'utf8');
const m = /async\\s+function\\s+waitForGeminiSettled\\s*\\(/.exec(src);
if (!m) throw new Error('missing waitForGeminiSettled');
let i = src.indexOf('{{', m.index);
let depth = 0, inStr = null, esc = false;
for (; i < src.length; i++) {{
  const ch = src[i];
  if (inStr) {{
    if (esc) {{ esc = false; continue; }}
    if (ch === '\\\\') {{ esc = true; continue; }}
    if (ch === inStr) inStr = null;
    continue;
  }}
  if (ch === "'" || ch === '"' || ch === '`') {{ inStr = ch; continue; }}
  if (ch === '{{') depth++;
  else if (ch === '}}') {{ depth--; if (depth === 0) break; }}
}}
const fnSrc = src.slice(m.index, i + 1);
const mod = await import('data:text/javascript;base64,' + Buffer.from(
  'const sleep = async () => {{}};\\n' + fnSrc + '\\nexport {{ waitForGeminiSettled }};\\n',
  'utf8'
).toString('base64'));

let ticks = 0;
const cdpBlank = {{ async evalJs() {{ ticks++; return {{ label: '', loading: false, hasChrome: false }}; }} }};
const settled = await mod.waitForGeminiSettled(cdpBlank, Date.now() - 12000, Date.now() + 40000);
if (settled !== false || ticks !== 2) throw new Error(`expected early exit in 2 ticks, got settled=${{settled}} ticks=${{ticks}}`);
console.log('REPLAY_GEMINI_OK');
"""
        res = subprocess.run(
            ["node", "--input-type=module", "-e", js_harness],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr or res.stdout)
        self.assertIn("REPLAY_GEMINI_OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
