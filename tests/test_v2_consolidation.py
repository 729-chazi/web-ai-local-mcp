import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import activity_monitor
import headless_resume
import local_subagent
import sandbox_mac
import server


def _run(coro):
    return asyncio.run(coro)


class TestV2ToolMatrix(unittest.TestCase):
    def test_default_tool_count_and_annotations(self):
        tools = _run(server.mcp.list_tools())
        names = {t.name for t in tools}

        expected_ro = {
            "inspect_project",
            "list_files",
            "read_file",
            "search_files",
            "wait_background_job",
            "read_image",
            "capture_simulator",
            "capture_web_page",
            "ask_local_ai",
            "skills",
            "read_project_memory",
            "read_handoff",
        }
        expected_rw = {
            "write_file",
            "edit_file",
            "run_command",
            "control_background_job",
            "save_project_memory",
            "write_handoff",
            "worktree_manage",
            "swarm",
            "work_gate",
        }
        if server.ALLOW_GUI_SUDO:
            expected_rw.add("run_admin_command")
        if getattr(server, "ENABLE_DELEGATE", False):
            expected_ro.add("get_pending_task")
            expected_rw.add("report_task_done")

        self.assertEqual(names, expected_ro | expected_rw)
        self.assertEqual(server.SERVER_VERSION, "2.4.10")

        for t in tools:
            ann = t.annotations
            self.assertIsNotNone(ann, f"Missing annotations for {t.name}")
            ro_hint = getattr(ann, "readOnlyHint", None)
            if ro_hint is None:
                ro_hint = getattr(ann, "read_only_hint", None)
            if t.name in expected_ro:
                self.assertTrue(ro_hint, f"{t.name} must have readOnlyHint=True")
            else:
                self.assertFalse(ro_hint, f"{t.name} must have readOnlyHint=False")

    def test_instructions_free_of_personal_paths(self):
        self.assertNotIn("/Users/", server.SERVER_INSTRUCTIONS)


class TestV2FileAndSearchTools(unittest.TestCase):
    def setUp(self):
        self._orig_mode = server.get_permission_mode()
        server.set_permission_mode("full")
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mcp_v2_test_")
        self.root = Path(self.tmpdir.name)
        self.py_file = self.root / "sample.py"
        self.py_file.write_text(
            "def alpha_helper(x):\n"
            "    return x + 1\n\n"
            "def beta_worker(y):\n"
            "    total = alpha_helper(y)\n"
            "    return total * 2\n\n"
            "class GammaService:\n"
            "    def compute_value(self, z):\n"
            "        return beta_worker(z) + 10\n",
            encoding="utf-8",
        )
        self.txt_file = self.root / "notes.txt"
        self.txt_file.write_text("line1\nline2\nline3\nline4\nline5\n", encoding="utf-8")

    def tearDown(self):
        server.set_permission_mode(self._orig_mode)
        self.tmpdir.cleanup()

    def test_read_file_modes_symbol_fuzzy_and_batch(self):
        # Info mode
        info_out = _run(server.read_file(path=str(self.py_file), mode="info"))
        self.assertIn("sample.py", info_out)
        self.assertIn("行", info_out)

        # Outline mode
        outline_out = _run(server.read_file(path=str(self.py_file), mode="outline"))
        self.assertIn("alpha_helper", outline_out)
        self.assertIn("GammaService", outline_out)

        # Exact symbol read
        sym_out = _run(server.read_file(path=str(self.py_file), symbol="beta_worker"))
        self.assertIn("def beta_worker(y):", sym_out)
        self.assertIn("return total * 2", sym_out)

        # Fuzzy symbol miss returns close matches
        miss_out = _run(server.read_file(path=str(self.py_file), symbol="beta_workr"))
        self.assertIn("beta_worker", miss_out)

        # Negative start_line tail read
        tail_out = _run(server.read_file(path=str(self.txt_file), start_line=-2))
        self.assertIn("line4", tail_out)
        self.assertIn("line5", tail_out)
        self.assertNotIn("line1", tail_out)

        # Batch mixed modes + negative start_line + symbol
        batch_out = _run(
            server.read_file(
                files=[
                    {"path": str(self.py_file), "mode": "outline"},
                    {"path": str(self.py_file), "mode": "info"},
                    {"path": str(self.py_file), "symbol": "alpha_helper"},
                    {"path": str(self.txt_file), "start_line": -2},
                ]
            )
        )
        self.assertIn("GammaService", batch_out)
        self.assertIn("def alpha_helper(x):", batch_out)
        self.assertIn("line5", batch_out)

    def test_search_files_all_modes_and_batch(self):
        # matches mode with context
        m_out = _run(server.search_files(query="beta_worker", path=str(self.root), context_lines=1))
        self.assertIn("sample.py", m_out)
        self.assertIn("beta_worker", m_out)

        # files mode
        f_out = _run(server.search_files(query="alpha_helper", path=str(self.root), mode="files"))
        self.assertIn("sample.py", f_out)

        # symbols mode (AST body read)
        s_out = _run(server.search_files(query="alpha_helper(y)", path=str(self.root), mode="symbols"))
        self.assertIn("def beta_worker(y):", s_out)
        self.assertIn("return total * 2", s_out)

        # Batch queries across all 3 modes
        b_out = _run(
            server.search_files(
                path=str(self.root),
                queries=[
                    {"query": "line3", "mode": "matches"},
                    {"query": "GammaService", "mode": "files"},
                    {"query": "beta_worker(z)", "mode": "symbols"},
                ],
            )
        )
        self.assertIn("line3", b_out)
        self.assertIn("sample.py", b_out)
        self.assertIn("compute_value", b_out)

    def test_edit_file_batch_default_path_verify_rollback_and_permissions(self):
        _run(server.read_file(files=[str(self.txt_file), str(self.py_file)]))
        # Batch edits inheriting top-level default path
        res = _run(
            server.edit_file(
                path=str(self.txt_file),
                edits=[
                    {"old_text": "line1", "new_text": "LINE_ONE"},
                    {"old_text": "line5", "new_text": "LINE_FIVE"},
                ],
            )
        )
        self.assertIn("LINE_ONE", self.txt_file.read_text(encoding="utf-8"))
        self.assertIn("LINE_FIVE", self.txt_file.read_text(encoding="utf-8"))
        self.assertIn("批量", res)

        # Single edit + passing verify_command
        res_ok = _run(
            server.edit_file(
                path=str(self.py_file),
                old_text="return x + 1",
                new_text="return x + 2",
                verify_command=f"{sys.executable} -m py_compile {self.py_file}",
                verify_cwd=str(self.root),
            )
        )
        self.assertIn("通过", res_ok)
        self.assertIn("return x + 2", self.py_file.read_text(encoding="utf-8"))

        # Edit + failing verify_command with rollback_on_verify_fail=True
        before = self.py_file.read_text(encoding="utf-8")
        with mock.patch.dict(os.environ, {"MCP_SYNTAX_GATE": "0"}):
            res_rb = _run(
                server.edit_file(
                    path=str(self.py_file),
                    old_text="return x + 2",
                    new_text="return x + (broken",
                    verify_command=f"{sys.executable} -m py_compile {self.py_file}",
                    verify_cwd=str(self.root),
                    rollback_on_verify_fail=True,
                )
            )
        self.assertIn("回滚", res_rb)
        self.assertEqual(self.py_file.read_text(encoding="utf-8"), before)

        # Single edit with start_line/end_line + verify_command (B3 regression)
        res_range = _run(
            server.edit_file(
                path=str(self.txt_file),
                old_text="line2",
                new_text="LINE_TWO",
                start_line=1,
                end_line=3,
                verify_command="echo range_ok",
                verify_cwd=str(self.root),
            )
        )
        self.assertIn("通过", res_range)
        self.assertIn("LINE_TWO", self.txt_file.read_text(encoding="utf-8"))

        # Empty edits=[] with verify_command MUST be rejected (B2 regression)
        res_empty = _run(
            server.edit_file(
                edits=[],
                verify_command="echo should_not_run",
                verify_cwd=str(self.root),
            )
        )
        self.assertIn("错误", res_empty)
        self.assertNotIn("should_not_run", res_empty)

        # Permission check: in "edit" mode, verify_command MUST fail BEFORE modifying file
        server.set_permission_mode("edit")
        res_denied = _run(
            server.edit_file(
                path=str(self.py_file),
                old_text="return x + 2",
                new_text="return x + 999",
                verify_command="echo should_not_run",
                verify_cwd=str(self.root),
            )
        )
        self.assertIn("权限", res_denied)
        self.assertEqual(self.py_file.read_text(encoding="utf-8"), before)


class TestV2CommandAndBackgroundJobs(unittest.TestCase):
    def setUp(self):
        self._orig_mode = server.get_permission_mode()
        server.set_permission_mode("full")
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mcp_v2_cmd_")
        self.root = Path(self.tmpdir.name)

    def tearDown(self):
        server.set_permission_mode(self._orig_mode)
        self.tmpdir.cleanup()

    def test_run_command_single_batch_and_invalid_combo(self):
        out = _run(server.run_command(command="echo hello_v2", cwd=str(self.root)))
        self.assertIn("hello_v2", out)

        batch_out = _run(
            server.run_command(
                commands=["echo cmd_one", "echo cmd_two"],
                cwd=str(self.root),
                output_mode="raw",
            )
        )
        self.assertIn("cmd_one", batch_out)
        self.assertIn("cmd_two", batch_out)

        err_out = _run(
            server.run_command(
                commands=["echo a"],
                background=True,
                cwd=str(self.root),
            )
        )
        self.assertIn("不支持", err_out)

        # commands + auto_background=True MUST also be rejected (M6 regression)
        err_ab = _run(
            server.run_command(
                commands=["echo a"],
                auto_background=True,
                cwd=str(self.root),
            )
        )
        self.assertIn("不支持", err_ab)

    def test_background_job_lifecycle_wait_and_control(self):
        async def _lifecycle():
            # Launch interactive background job (interactive=True implies background=True)
            start_out = await server.run_command(
                command=f"{sys.executable} -u -c \"line=input(); print('GOT:' + line, flush=True)\"",
                cwd=str(self.root),
                interactive=True,
            )
            self.assertIn("bg-", start_out)
            self.assertIn("wait_background_job", start_out)
            self.assertIn("control_background_job", start_out)
            # Extract job_id (bg-xxxxxxxx)
            job_id = None
            for token in start_out.replace("`", " ").replace("：", " ").replace("（", " ").split():
                if token.startswith("bg-"):
                    job_id = token.strip(".,;:()[]{}\"")
                    break
            self.assertIsNotNone(job_id, f"Could not extract job_id from: {start_out}")

            # List all jobs via wait_background_job with empty IDs
            list_out = await server.wait_background_job()
            self.assertIn(job_id, list_out)

            # Snapshot via timeout_seconds=0
            snap_out = await server.wait_background_job(job_id=job_id, timeout_seconds=0)
            self.assertIn(job_id, snap_out)

            # Send stdin via control_background_job
            in_out = await server.control_background_job(job_id=job_id, action="input", text="ping_v2\n")
            self.assertNotIn("错误", in_out)

            # Wait for completion
            wait_out = await server.wait_background_job(job_id=job_id, timeout_seconds=10)
            self.assertIn("GOT:ping_v2", wait_out)

        _run(_lifecycle())

    def test_sample_proc_cpu_tree_aggregation(self):
        """v2.4.5 回归：_sample_proc_cpu_sync 汇总目标进程及所有后代子进程 CPU，并安全处理无效 PID。"""
        from types import SimpleNamespace
        from unittest import mock

        self.assertEqual(server._sample_proc_cpu_sync(0), "")
        self.assertEqual(server._sample_proc_cpu_sync(-5), "")
        self.assertEqual(server._sample_proc_cpu_sync(99999999), "")

        fake_ps = SimpleNamespace(
            returncode=0,
            stdout="100 1 0.5\n101 100 42.3\n102 101 17.2\n200 1 88.0\n",
        )
        with mock.patch.object(server.subprocess, "run", return_value=fake_ps):
            self.assertEqual(server._sample_proc_cpu_sync(100), "60.0")
            self.assertEqual(server._sample_proc_cpu_sync(999), "")

    def test_wait_background_job_incremental_and_activity_collapse(self):
        """v2.4.5 回归：长任务轮询返回增量日志、引导 75s、折叠连续空轮询活动日志并在第 3 次附带进程树活跃度。"""
        import time
        from unittest import mock

        async def _scenario():
            log_file = self.root / "bg_poll_test.log"
            log_file.write_text("line-1 initial output\n", encoding="utf-8")
            jid = "bg-v245test"
            now_wall = time.time()
            now_mono = time.monotonic()
            done_ev = asyncio.Event()
            server._BG_JOBS[jid] = {
                "job_id": jid,
                "session_id": "default",
                "command": "xcodebuild test",
                "cwd": str(self.root),
                "pid": os.getpid(),
                "proc": None,
                "log_path": str(log_file),
                "interactive": False,
                "started_at": now_wall - 10,
                "started_mono": now_mono - 10,
                "last_output_size": 0,
                "last_output_mono": now_mono,
                "last_stall_warn_mono": 0.0,
                "notified_finished": False,
                "finished_at": None,
                "finished_mono": 0.0,
                "returncode": None,
                "done_event": done_ev,
                "profile": "build",
                "profile_label": "编译/测试长任务",
                "stall_seconds": 600,
                "recommended_wait": 45,
            }
            recorded: list[tuple[str, str]] = []

            def _fake_record(action, target, summary, **kwargs):
                recorded.append((action, summary))

            async def _instant_wait(tasks, timeout=None, return_when=None):
                return set(), set(tasks)

            try:
                with (
                    mock.patch.object(server, "record_activity", side_effect=_fake_record),
                    mock.patch.object(asyncio, "wait", side_effect=_instant_wait),
                    mock.patch.object(server, "_sample_proc_cpu_sync", return_value="12.5") as cpu_mock,
                ):
                    # 第 1 次轮询：返回初始日志 + 引导 timeout_seconds=75 + 记录活动日志
                    out1 = await server.wait_background_job(job_id=jid, timeout_seconds=35)
                    self.assertIn("line-1 initial output", out1)
                    self.assertIn("timeout_seconds=75", out1)
                    self.assertEqual(len(recorded), 1)
                    self.assertIn("第 1 次轮询", recorded[0][1])

                    # 第 2 次轮询（无新日志）：不重复吐旧日志 + 折叠活动日志
                    out2 = await server.wait_background_job(job_id=jid, timeout_seconds=35)
                    self.assertIn("无新增日志输出", out2)
                    self.assertNotIn("line-1 initial output", out2)
                    self.assertIn("第 2 次轮询", out2)
                    self.assertEqual(len(recorded), 1)

                    # 第 3 次轮询（追加新日志）：仅吐新增增量 + 附带进程树 CPU 活跃度 + 仍折叠活动日志
                    with log_file.open("a", encoding="utf-8") as fp:
                        fp.write("line-2 fresh delta\n")
                    out3 = await server.wait_background_job(job_id=jid, timeout_seconds=35)
                    self.assertIn("本轮新增日志", out3)
                    self.assertIn("line-2 fresh delta", out3)
                    self.assertNotIn("line-1 initial output", out3)
                    self.assertIn("进程树 CPU 12.5%", out3)
                    self.assertEqual(len(recorded), 1)

                    # 瞬时快照（timeout_seconds=0）：返回完整尾部，状态行显示瞬时快照且不误报轮询次数，也不推进增量偏移
                    cpu_calls_before_snap = cpu_mock.call_count
                    offset_before_snap = server._BG_JOBS[jid]["last_reported_offset"]
                    with log_file.open("a", encoding="utf-8") as fp:
                        fp.write("line-3 after snap\n")
                    snap = await server.wait_background_job(job_id=jid, timeout_seconds=0)
                    self.assertIn("line-1 initial output", snap)
                    self.assertIn("line-3 after snap", snap)
                    self.assertIn("瞬时快照", snap)
                    self.assertNotIn("第 3 次轮询", snap)
                    self.assertEqual(cpu_mock.call_count, cpu_calls_before_snap)
                    self.assertEqual(server._BG_JOBS[jid]["last_reported_offset"], offset_before_snap)
                    self.assertEqual(len(recorded), 2)

                    # 第 4 次轮询（仍可看到 line-3 增量并折叠活动日志）
                    out4 = await server.wait_background_job(job_id=jid, timeout_seconds=35)
                    self.assertIn("line-3 after snap", out4)
                    self.assertEqual(len(recorded), 2)

                    # 第 5 次轮询（追加纯空白增量 + 触发每 5 次汇总活动日志）
                    with log_file.open("a", encoding="utf-8") as fp:
                        fp.write("   \n\n")
                    out5 = await server.wait_background_job(job_id=jid, timeout_seconds=35)
                    self.assertIn("空白输出", out5)
                    self.assertEqual(len(recorded), 3)
                    self.assertIn("第 5 次轮询", recorded[-1][1])

                    # 日志截断回绕（size < prev_offset）安全回退读取新内容
                    log_file.write_text("reset\n", encoding="utf-8")
                    out6 = await server.wait_background_job(job_id=jid, timeout_seconds=35)
                    self.assertIn("reset", out6)

                    # 卡顿告警分支也附带进程树 CPU 活跃度
                    server._BG_JOBS[jid]["last_output_mono"] = time.monotonic() - 700
                    stall_out = await server.wait_background_job(job_id=jid, timeout_seconds=35)
                    self.assertIn("⚠️ 警告", stall_out)
                    self.assertIn("进程树 CPU 12.5%", stall_out)

                    # 完成后正常记完成事件并清零 poll_count
                    server._BG_JOBS[jid]["finished_at"] = time.time()
                    server._BG_JOBS[jid]["returncode"] = 0
                    done_ev.set()
                    fin_out = await server.wait_background_job(job_id=jid, timeout_seconds=35)
                    self.assertIn("退出码：0", fin_out)
                    self.assertEqual(server._BG_JOBS[jid]["poll_count"], 0)
                    self.assertEqual(len(recorded), 4)
                    self.assertIn("完成 1/1", recorded[-1][1])
            finally:
                server._BG_JOBS.pop(jid, None)

        _run(_scenario())


class TestV2ContextAndPrivacyHooks(unittest.TestCase):
    def setUp(self):
        self._orig_mode = server.get_permission_mode()
        server.set_permission_mode("full")
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mcp_v2_ctx_")
        self.root = Path(self.tmpdir.name)
        (self.root / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")

    def tearDown(self):
        server.set_permission_mode(self._orig_mode)
        self.tmpdir.cleanup()

    def test_memory_skills_handoff_and_inspect_project(self):
        # Save and read project memory
        save_out = _run(
            server.save_project_memory(
                project_path=str(self.root),
                title="v2 test card",
                content="Remember to keep tools cohesive.",
                category="architecture",
            )
        )
        self.assertIn("v2", save_out.lower())

        list_mem = _run(server.read_project_memory(project_path=str(self.root)))
        self.assertIn("v2 test card", list_mem)

        # Skills listing works without error
        sk_out = _run(server.skills(project_path=str(self.root)))
        self.assertIsInstance(sk_out, str)

        # Handoff write + read + clear (isolated project name)
        proj_tag = f"unit-test-v2-{os.getpid()}"
        w_out = _run(
            server.write_handoff(
                action="save",
                project=proj_tag,
                project_path=str(self.root),
                goal="Verify v2 handoff",
                next_step="cleanup",
            )
        )
        self.assertIn(proj_tag, w_out)
        r_out = _run(server.read_handoff(action="load", project=proj_tag))
        self.assertIn("Verify v2 handoff", r_out)
        c_out = _run(server.write_handoff(action="clear", project=proj_tag))
        self.assertIn("已清空", c_out)

        # inspect_project returns lightweight counts & non-empty memory_id
        insp = _run(server.inspect_project(path=str(self.root)))
        self.assertIn("pyproject.toml", insp)
        self.assertIn("项目记忆", insp)
        self.assertNotIn("- `` ", insp)

    def test_privacy_decoupling_hooks(self):
        # External AI CLI hook
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOCAL_MCP_EXTERNAL_AI_CMD", None)
            with self.assertRaises(RuntimeError) as ctx:
                local_subagent._resolve_external_ai_command()
            self.assertIn("LOCAL_MCP_EXTERNAL_AI_CMD", str(ctx.exception))

        with mock.patch.dict(os.environ, {"LOCAL_MCP_EXTERNAL_AI_CMD": "/bin/echo --flag"}, clear=False):
            cmd = local_subagent._resolve_external_ai_command()
            self.assertEqual(cmd, ["/bin/echo", "--flag"])

        # External AI CLI rejects relative path with separator (M2 regression)
        with mock.patch.dict(os.environ, {"LOCAL_MCP_EXTERNAL_AI_CMD": "./relative/cli"}, clear=False):
            with self.assertRaises(ValueError):
                local_subagent._resolve_external_ai_command()

        # Sandbox & file-tool shared extra protected dirs (B1 regression)
        vault_dir = self.root / "private_vault"
        vault_dir.mkdir(exist_ok=True)
        vault_file = vault_dir / "secret.txt"
        vault_file.write_text("top_secret_data", encoding="utf-8")
        with mock.patch.dict(os.environ, {"LOCAL_MCP_EXTRA_PROTECTED_DIRS": str(vault_dir)}, clear=False):
            dirs = sandbox_mac._parse_extra_protected_dirs()
            self.assertIn(os.path.realpath(str(vault_dir)), dirs)
            profile = sandbox_mac.build_seatbelt_profile()
            self.assertIn(os.path.realpath(str(vault_dir)), profile)
            # Python read_file MUST also block files inside LOCAL_MCP_EXTRA_PROTECTED_DIRS
            blocked_read = _run(server.read_file(path=str(vault_file)))
            self.assertIn("安全拦截", blocked_read)
            self.assertNotIn("top_secret_data", blocked_read)

        # Headless resume external accounts dir (opt-in generic hook)
        hr_src = (REPO_ROOT / "headless_resume.py").read_text(encoding="utf-8").lower()
        self.assertIn("local_mcp_external_accounts_dir", hr_src)

    def test_activity_monitor_v1_and_v2_compatibility(self):
        for tool in (
            "skills",
            "read_handoff",
            "write_handoff",
            "control_background_job",
            "wait_background_job",
            "batch_read_files",
            "get_file_outline",
            "search_and_read",
            "batch_edit_and_verify",
            "start_background_command",
            "session_handoff",
            "run_local_subagents",
        ):
            self.assertIn(tool, activity_monitor._ACTION_CLEAN_LABELS, f"Missing label for {tool}")


class TestHeadlessChromeLifecycle(unittest.TestCase):
    """v2.4.10：无头浏览器正常关闭、默认不从外部配置目录拷登录 Cookie。按源码形状检查，先剥掉注释。"""

    def setUp(self):
        import re as _re
        src = (Path(__file__).resolve().parents[1] / "scripts" / "headless-resume-worker.mjs").read_text(encoding="utf-8")
        src = _re.sub(r"/\*.*?\*/", "", src, flags=_re.S)
        self.src = _re.sub(r"(?m)^\s*//.*$|\s//[^'\"`\n]*$", "", src)

    def test_external_cookie_sync_defaults_off_and_gates_every_path(self):
        self.assertIn("envSwitch('MCP_SYNC_EXTERNAL_COOKIES', false)", self.src)
        self.assertEqual(self.src.count("&& syncExternalCookiesEnabled()"), 5)
        self.assertEqual(self.src.count("first.reason === 'auth_required' && syncExternalCookiesEnabled()"), 3)

    def test_cookie_reader_closes_only_through_graceful_close(self):
        start = self.src.index("async function extractGoogleCookiesFromProfile")
        end = self.src.index("async function injectCookiesIntoBrowser")
        body = self.src[start:end]
        self.assertNotIn("Browser.close", body)
        self.assertIn("closeChromeGracefully(proc, freePort)", body)

    def test_pool_closers_use_graceful_close(self):
        for name in ("async function restartAccountBrowser", "async function closeWatcherAccount", "async function killAllChromes"):
            start = self.src.index(name)
            body = self.src[start:start + 1500]
            self.assertIn("closeChromeGracefully(", body, name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
