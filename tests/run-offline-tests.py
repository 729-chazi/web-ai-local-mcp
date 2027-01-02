#!/usr/bin/env python3
"""Run local fixtures in a disposable, credential-free checkout, never the live install.

Usage: python3 tests/run-offline-tests.py [tests.test_module[.Class[.method]] ...] [-v]
Without arguments, runs the fixed approved installed fixture list. macOS sandbox is required;
the command fails closed if it cannot isolate the test process.
"""
from pathlib import Path
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile


# Product source/fixtures only. In particular no .env, .mcp_secret, actual
# handoff, activity, review reports, archives, databases or Git history.
SOURCE_FILES = (
    ".env.example", ".github/workflows/ci.yml", ".gitignore", "CHANGELOG.md", "CONTRIBUTING.md", "LICENSE",
    "README.md", "README.zh-CN.md", "ROADMAP.md", "SECURITY.md",
    "activity_monitor.py", "activity_scope.py", "assets/icon.png", "assets/icon.svg",
    "checkpoints.py",
    "chrome-extension/README.md", "chrome-extension/background.js",
    "chrome-extension/content.js", "chrome-extension/logic.js",
    "chrome-extension/manifest.json", "chrome-extension/popup.html",
    "chrome-extension/popup.js",
    "code_graph.py", "code_outline.py", "delegate_records.py",
    "examples/CLAUDE_DELEGATE_RULE.md", "headless_resume.py", "hooks_engine.py",
    "interactive_handoff.py", "local_subagent.py", "mcp_server/__init__.py",
    "mcp_server/auth.py", "mcp_server/auth_utils.py",
    "mcp_server/code_mode.py", "mcp_server/context_pack.py", "mcp_server/diagnostics.py",
    "mcp_server/doctor.py", "mcp_server/file_utils.py", "mcp_server/read_cache.py",
    "mcp_server/runtime_sync.py", "mcp_server/session_budget.py",
    "mcp_server/soft_cooldown.py", "mcp_server/state_db.py",
    "mcp_server/tool_metrics.py", "mcp_server/toolsets.py",
    "mcp_server/work_gate_tool.py",
    "orchestrator/__init__.py", "orchestrator/guard.py", "orchestrator/redteam.py",
    "orchestrator/shell_parser.py", "orchestrator/sibling_radar.py",
    "package.json", "package-lock.json",
    "project_memory.py", "pyproject.toml", "remote_view.py",
    "requirements.txt", "safety.py", "sandbox_mac.py", "scripts/capture-web-page.mjs",
    "scripts/delegate-to-gemini.py", "scripts/delegate_explore.py",
    "scripts/gemini-mcp-auto-resume.user.js", "scripts/headless-resume-worker.mjs",
    "scripts/worker/aistudio-pw.mjs", "scripts/worker/axtree.mjs",
    "scripts/worker/browser-pool.mjs", "scripts/worker/cdp-client.mjs",
    "scripts/worker/gemini-pw.mjs", "scripts/worker/playwright-worker.mjs",
    "secrets_guard.py", "server.py", "skills/swarm-mode/SKILL.md", "skills_scanner.py",
    "start.bat", "start.ps1", "start.sh", "static/activity.html", "task_bus.py",
    "tests/fixtures/dom/aistudio_quota_with_partial.json",
    "tests/fixtures/dom/gemini_blank_skeleton_shell.html",
    "tests/fixtures/dom/gemini_lr26_nested_sidenav.html",
    "web_capture.py",
)


# Fixed installed public fixture list; review additions rather than discovering
# arbitrary personal or in-progress test_*.py files.
TEST_FILES = (
    'test_activity_grouping.py',
    'test_code_graph.py',
    'test_command_guard_hook.py',
    'test_delegate_progress_delivery.py',
    'test_delegate_round_policy.py',
    'test_runtime_sync.py',
    'test_v2_10_batch1_metrics_and_locks.py',
    # test_v2_10_batch2_doctor.py binds loopback sockets (denied inside Seatbelt sandbox); runs in CI unittest
    'test_v2_10_batch3_bus_snapshot.py',
    'test_v2_10_batch4_auth_module.py',
    'test_v2_10_headless_hidden_handoff.py',
    'test_v2_1_batch1.py',
    'test_v2_1_batch2.py',
    'test_v2_2_1_ai_studio.py',
    'test_v2_2_2_model_lock.py',
    'test_v2_2_3_auto_context_sim.py',
    'test_v2_2_4_aistudio_rotation.py',
    'test_v2_2_5_reliability.py',
    'test_v2_2_batch1.py',
    'test_v2_2_batch2.py',
    'test_v2_3_orchestrator.py',
    'test_v2_4_parallel_explore.py',
    'test_v2_7_code_mode_handoff.py',
    'test_v2_7_diagnostics_context.py',
    'test_v2_8_efficiency.py',
    # test_v2_9_auth_and_sandbox.py invokes nested sandbox-exec (denied inside Seatbelt sandbox); runs in CI unittest
    'test_v2_9_axtree.py',
    'test_v2_9_delegate_wait_ended.py',
    'test_v2_9_dom_replay.py',
    'test_v2_9_full_audit_fixes.py',
    'test_v2_9_full_audit_round2.py',
    'test_v2_9_observability_batch1.py',
    'test_v2_9_observability_batch2.py',
    'test_v2_9_observability_batch3.py',
    'test_v2_9_permission_background.py',
    'test_v2_9_symbol_edit_and_cooldown.py',
    'test_v2_9_toolsets.py',
    'test_v2_consolidation.py',
    'test_v3_m1_state_db.py',
    'test_v3_m2_playwright_worker.py',
    'test_v3_m3_chrome_extension.py',
)


def _copy_source(root: Path, destination: Path) -> None:
    test_dir = root / "tests"
    if not test_dir.is_dir() or test_dir.is_symlink():
        raise ValueError("unsafe local tests directory")
    tests = tuple("tests/" + n for n in TEST_FILES)
    for rel in (*SOURCE_FILES, *tests):
        src = root / rel
        # No symlink traversal, no recursive copy of user/runtime data.
        before = src.lstat()
        if src.resolve(strict=True) != src or not stat.S_ISREG(before.st_mode):
            raise ValueError("unsafe fixture source")
        dst = destination / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source_file:
            opened = os.fstat(source_file.fileno())
            if (not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
                    or src.resolve(strict=True) != src):
                raise ValueError("fixture source changed")
            with dst.open("xb") as destination_file:
                shutil.copyfileobj(source_file, destination_file)


def _sandbox_profile(work: Path, real_home: Path, install: Path) -> str:
    quote = lambda path: json.dumps(str(path), ensure_ascii=False)
    # Deny the known real-state/credential trees and installed config/log
    # files, while allowing the installed interpreter and venv to load.
    # An all-HOME deny would also prevent uv's managed Python from executing.
    private_dirs = [real_home / n for n in (
        ".gemini-local-mcp", ".web-ai-local-mcp", ".claude", ".agents",
        ".codex", ".ssh", ".gnupg", ".aws", ".config",
        "Desktop", "Documents", "Downloads", "Pictures", "Movies", "Music",
    )] + [install / n for n in ("logs", ".git")] + [Path("/Volumes")]
    private_files = [install / n for n in (
        ".env", ".env.secrets", ".mcp_secret", ".env.example",
        "activity.jsonl", "activity.log", "group_names.json",
    )]
    deny_reads = "(deny file-read* " + " ".join(
        ["(subpath " + quote(p) + ")" for p in private_dirs]
        + ["(literal " + quote(p) + ")" for p in private_files]
    ) + ")"
    return (
        "(version 1)(allow default)(deny network*)"
        "(deny file-write*)(allow file-write* (subpath " + quote(work) + ") (literal \"/dev/null\"))"
        + deny_reads +
        "(deny process-exec (literal \"/usr/bin/open\") (literal \"/usr/bin/osascript\")"
        " (literal \"/usr/bin/xcrun\") (literal \"/usr/bin/xcodebuild\")"
        " (subpath \"/Applications/Google Chrome.app\") (subpath \"/Applications/Google Chrome Canary.app\")"
        " (subpath \"/Applications/Chromium.app\") (subpath \"/Applications/Brave Browser.app\")"
        " (subpath \"/Applications/Microsoft Edge.app\"))"
    )


def main(argv=None, *, source_root=None, runtime_venv=None) -> int:
    sandbox = Path("/usr/bin/sandbox-exec")
    if sys.platform != "darwin" or not sandbox.is_file():
        print("Offline tests require the macOS sandbox; refusing an unsafe run.", file=sys.stderr)
        return 2
    root = Path(source_root or Path(__file__).resolve().parents[1]).resolve(strict=True)
    venv = Path(runtime_venv or root / ".venv").resolve(strict=True)
    python = venv / "bin" / "python"
    if not python.is_file():
        print("No installed local test interpreter.", file=sys.stderr)
        return 2
    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve(strict=True)
    supplied = list(sys.argv[1:] if argv is None else argv)
    flags = {"-v", "--verbose", "-q", "--quiet", "-f", "--failfast", "-b", "--buffer"}
    selectors = [arg for arg in supplied if arg not in flags]
    if any(not re.fullmatch(r"tests\.test_[A-Za-z0-9_]+(?:\.[A-Za-z_][A-Za-z0-9_]*){0,2}", arg)
           or arg.split(".")[1] + ".py" not in TEST_FILES for arg in selectors):
        print("Select only copied tests by dotted tests.test_module names.", file=sys.stderr)
        return 2
    args = supplied if selectors else ["discover", "-s", "tests", *supplied]
    with tempfile.TemporaryDirectory(prefix="webai-offline-tests-") as temp:
        work = Path(temp).resolve(strict=True)
        # TMPDIR from a caller may be the actual home or external drive;
        # refuse rather than grant an exception there.
        if work == real_home or real_home in work.parents or Path("/Volumes") in work.parents:
            print("No safe isolated temporary directory.", file=sys.stderr)
            return 2
        work.chmod(0o700)
        source, home, tmp = (work / name for name in ("source", "home", "tmp"))
        source.mkdir();home.mkdir(mode=0o700);tmp.mkdir(mode=0o700)
        _copy_source(root, source)
        (source / ".mcp_secret").write_text("offline-fixture-secret-not-a-real-credential", encoding="utf-8")
        (source / ".mcp_secret").chmod(0o600)
        env = {
            "HOME": str(home), "USERPROFILE": str(home), "TMPDIR": str(tmp),
            "LOCAL_MCP_HOME": str(home), "LOCAL_MCP_WORKSPACE": str(source),
            "PATH": "/Library/Developer/CommandLineTools/usr/bin:/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin",
            "PYTHONDONTWRITEBYTECODE": "1", "LANG": "en_US.UTF-8", "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        profile = _sandbox_profile(work, real_home, venv.parent)
        result = subprocess.run([str(sandbox), "-p", profile, str(python), "-m", "unittest", *args],
                                cwd=source, env=env, check=False)
        return result.returncode


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as exc:
        print("Unable to prepare isolated tests; no unsandboxed fallback.", file=sys.stderr)
        raise SystemExit(2)
