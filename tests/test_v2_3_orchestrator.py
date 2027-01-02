"""v2.3.0 自动监工护栏系统（Orchestrator / 落盘前语法门禁 / 同源雷达 / 防死磕 / 提交门禁）单测。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import hooks_engine
from orchestrator import guard as orch_guard
from orchestrator import redteam as orch_redteam
from orchestrator import sibling_radar as orch_radar
import server


def _run(coro):
    return asyncio.run(coro)


class TestV23OrchestratorGuard(unittest.TestCase):
    def setUp(self):
        self._orig_mode = server.get_permission_mode()
        server.set_permission_mode("full")
        orch_guard.reset_all_sessions()
        with server._LAST_GATE_SCOPE_LOCK:
            server._LAST_GATE_SCOPE_BY_SID.clear()
        hooks_engine.reset_action_rule_reminders()
        self.tmpdir = tempfile.TemporaryDirectory(prefix="mcp_v23_test_")
        self.root = Path(self.tmpdir.name)
        self.py_file = self.root / "app.py"
        self.py_file.write_text(
            "def compute_total(x):\n"
            "    return x + 1\n\n"
            "def run_job(y):\n"
            "    return compute_total(y) * 2\n",
            encoding="utf-8",
        )
        self.other_file = self.root / "helper.py"
        self.other_file.write_text("VALUE = 1\n", encoding="utf-8")

    def tearDown(self):
        orch_guard.reset_all_sessions()
        with server._LAST_GATE_SCOPE_LOCK:
            server._LAST_GATE_SCOPE_BY_SID.clear()
        hooks_engine.reset_action_rule_reminders()
        server.set_permission_mode(self._orig_mode)
        self.tmpdir.cleanup()

    def _scope_sid(self, path_or_dir: Path | None = None) -> str:
        return server._scope_sid_for_path("default", path_or_dir or self.root, remember=False)

    def _enter_execute_via_plan(self, files: list[Path]) -> str:
        with mock.patch.dict(os.environ, {"MCP_REDTEAM_ENABLED": "0"}):
            return _run(
                server.work_gate(
                    action="submit_plan",
                    goal="单测解锁执行态",
                    current_state="已阅读目标文件",
                    alternatives="方案 A 直接修改",
                    sibling_scan="N/A: 单元测试隔离环境",
                    planned_files=[str(f) for f in files],
                    verify_plan="unittest",
                )
            )

    def test_read_before_edit_fast_track_and_line_range(self):
        # 未读已有文件直接 edit_file -> 拦截
        blocked = _run(server.edit_file(path=str(self.py_file), old_text="return x + 1", new_text="return x + 2"))
        self.assertIn("先读后改", blocked)
        self.assertIn("return x + 1", self.py_file.read_text(encoding="utf-8"))

        # 未读已有文件直接 write_file(overwrite=True) -> 拦截
        blocked_w = _run(server.write_file(path=str(self.py_file), content="x = 1\n", overwrite=True))
        self.assertIn("先读后改", blocked_w)

        # 新建不存在的文件放行，且自动登记为已读，紧接着 edit_file 不会被误拦
        new_file = self.root / "fresh.py"
        ok_new = _run(server.write_file(path=str(new_file), content="A = 1\n", overwrite=True))
        self.assertIn("已写入文件", ok_new)
        self.assertTrue(new_file.is_file())
        ok_follow = _run(server.edit_file(path=str(new_file), old_text="A = 1", new_text="A = 2"))
        self.assertIn("已修改文件", ok_follow)

        # 先 read_file 后做单文件小改动 -> 快车道放行 + 附带状态心跳
        _run(server.read_file(path=str(self.py_file)))
        ok_edit = _run(server.edit_file(path=str(self.py_file), old_text="return x + 1", new_text="return x + 2"))
        self.assertIn("已修改文件", ok_edit)
        self.assertIn("[Gate:", ok_edit)
        self.assertIn("单测: 未跑", ok_edit)
        self.assertIn("独立审查: 未过", ok_edit)

        # 大文件仅读 1-5 行时修改第 80 行 -> 行区未读拦截
        big_file = self.root / "big.py"
        big_file.write_text("\n".join(f"X_{i} = {i}" for i in range(1, 101)) + "\n", encoding="utf-8")
        _run(server.read_file(path=str(big_file), start_line=1, end_line=5))
        out_of_range = _run(server.edit_file(path=str(big_file), old_text="X_80 = 80", new_text="X_80 = 999"))
        self.assertIn("尚未阅读", out_of_range)

        # 全量覆写 30 行（即使总行数相同）不能绕过 15 行快车道
        _run(server.read_file(path=str(big_file)))
        rewritten = "\n".join(f"Y_{i} = {i}" for i in range(1, 101)) + "\n"
        blocked_rewrite = _run(server.write_file(path=str(big_file), content=rewritten, overwrite=True))
        self.assertIn("请先提交方案", blocked_rewrite)

    def test_auto_plan_mechanical_checks_max_files_and_redteam_auto_unlock(self):
        # 多文件批量改动在 PLAN 态被拦截
        _run(server.read_file(files=[str(self.py_file), str(self.other_file)]))
        blocked = _run(
            server.edit_file(
                edits=[
                    {"path": str(self.py_file), "old_text": "return x + 1", "new_text": "return x + 3"},
                    {"path": str(self.other_file), "old_text": "VALUE = 1", "new_text": "VALUE = 2"},
                ]
            )
        )
        self.assertIn("请先提交方案", blocked)

        # 未做 search_files 直接提交方案 -> 机械检查拒绝
        no_search = _run(
            server.work_gate(
                action="submit_plan",
                goal="更新计算逻辑",
                current_state="已阅读 app.py 与 helper.py",
                alternatives="方案 A 直接改；方案 B 拆辅助函数",
                sibling_scan="暂未发现其他调用",
                planned_files=[str(self.py_file), str(self.other_file)],
                verify_plan="运行 unittest",
            )
        )
        self.assertIn("尚未调用 search_files", no_search)

        # 搜索不存在目录失败不应被计入同源排查
        _run(server.search_files(query="compute_total", path=str(self.root / "nonexistent_dir")))
        self.assertEqual(orch_guard.get_session_snapshot(self._scope_sid())["searched_queries_count"], 0)

        # 执行有效 search_files 后，mock 免费红队返回 warn -> 自动解锁 EXECUTE 并带出红队提醒
        _run(server.search_files(query="compute_total", path=str(self.root)))
        fake_rt = {
            "ok": True,
            "account_id": "acct-3",
            "text": '{"verdict":"warn","blockers":[],"warnings":["注意负数输入边界"],"missed_siblings":[],"better_approach":""}',
        }
        with mock.patch("headless_resume.run_aistudio_web_task", return_value=fake_rt):
            plan_res = _run(
                server.work_gate(
                    action="submit_plan",
                    goal="更新计算逻辑",
                    current_state="已阅读 app.py 与 helper.py",
                    alternatives="方案 A 直接改；方案 B 拆辅助函数",
                    sibling_scan="已全仓搜索 compute_total，仅 app.py 内部调用",
                    planned_files=[str(self.py_file), str(self.other_file)],
                    verify_plan="运行 unittest",
                )
            )
        self.assertIn("自动解锁 EXECUTE", plan_res)
        self.assertIn("注意负数输入边界", plan_res)

        # 进入 EXECUTE 后多文件批量修改放行
        ok_batch = _run(
            server.edit_file(
                edits=[
                    {"path": str(self.py_file), "old_text": "return x + 1", "new_text": "return x + 3"},
                    {"path": str(self.other_file), "old_text": "VALUE = 1", "new_text": "VALUE = 2"},
                ]
            )
        )
        self.assertIn("批量原子修改完成", ok_batch)

        # 超过 MCP_ORCHESTRATOR_MAX_AUTO_FILES 阈值 -> 暂停 BLOCKED_NEED_USER
        many_files = [str(self.root / f"new_{i}.py") for i in range(9)]
        with mock.patch.dict(os.environ, {"MCP_REDTEAM_ENABLED": "0", "MCP_ORCHESTRATOR_MAX_AUTO_FILES": "8"}):
            over_res = _run(
                server.work_gate(
                    action="submit_plan",
                    goal="大范围重构",
                    current_state="已排查",
                    alternatives="分批或一次性",
                    sibling_scan="已全仓搜索",
                    planned_files=many_files,
                    verify_plan="全量单测",
                )
            )
        self.assertIn("超过自动放行阈值 8 个文件", over_res)
        self.assertEqual(orch_guard.get_session_snapshot(self._scope_sid())["phase"], "BLOCKED_NEED_USER")

    def test_redteam_blocker_pauses_and_approve_only_from_blocked(self):
        # PLAN 态直接调用 approve_plan 必须被拒绝（防绕过 submit_plan）
        bad_approve = _run(server.work_gate(action="approve_plan", reason="bypass"))
        self.assertIn("错误：当前阶段为 PLAN", bad_approve)

        _run(server.read_file(path=str(self.py_file)))
        _run(server.search_files(query="compute_total", path=str(self.root)))
        fake_block = {
            "ok": True,
            "account_id": "acct-1",
            "text": '{"verdict":"block","blockers":["会破坏下游数据格式兼容"],"warnings":[],"missed_siblings":["legacy.py"]}',
        }
        with mock.patch("headless_resume.run_aistudio_web_task", return_value=fake_block):
            res = _run(
                server.work_gate(
                    action="submit_plan",
                    goal="改数据结构",
                    current_state="读完 app.py",
                    alternatives="直接替换字段",
                    sibling_scan="搜过 compute_total",
                    planned_files=[str(self.py_file)],
                    verify_plan="单测",
                )
            )
        self.assertIn("停手门禁", res)
        self.assertIn("会破坏下游数据格式兼容", res)

        # BLOCKED_NEED_USER 期间写操作全部拦截
        blocked_edit = _run(server.edit_file(path=str(self.py_file), old_text="return x + 1", new_text="return x + 9"))
        self.assertIn("等待用户拍板", blocked_edit)

        # 用户拍板后 approve_plan 解锁
        app_res = _run(server.work_gate(action="approve_plan", reason="用户确认允许"))
        self.assertIn("解锁 EXECUTE", app_res)
        ok_edit = _run(server.edit_file(path=str(self.py_file), old_text="return x + 1", new_text="return x + 9"))
        self.assertIn("已修改文件", ok_edit)

    def test_redteam_degrades_gracefully_and_json_decoder_handles_prose(self):
        # _extract_json_object 支持前后夹杂大括号的散文
        raw = 'Note: {ignore me} here is the verdict: {"verdict": "warn", "warnings": ["check edge"]} done {end}.'
        parsed = orch_redteam._extract_json_object(raw)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["verdict"], "warn")

        _run(server.read_file(path=str(self.py_file)))
        _run(server.search_files(query="compute_total", path=str(self.root)))
        with mock.patch(
            "headless_resume.run_aistudio_web_task",
            return_value={"ok": False, "reason": "quota_exceeded", "error": "配额已满"},
        ) as m_rt, mock.patch.dict(os.environ, {"MCP_REDTEAM_TIMEOUT": ""}, clear=False):
            self.assertEqual(orch_redteam.get_redteam_timeout(), 85.0)
            res = _run(
                server.work_gate(
                    action="submit_plan",
                    goal="测试降级",
                    current_state="已读",
                    alternatives="无其他",
                    sibling_scan="已搜",
                    planned_files=[str(self.py_file)],
                    verify_plan="单测",
                )
            )
        self.assertTrue(m_rt.call_args.kwargs.get("fail_fast_if_busy"))
        self.assertIn("自动解锁 EXECUTE", res)
        self.assertIn("红队质询降级", res)

    def test_pre_write_syntax_gate_rejects_broken_py_json_js_empty_json_null_and_custom_cmd(self):
        # 1. Python 语法错误拒写且不破坏原文件
        _run(server.read_file(path=str(self.py_file)))
        bad_py = _run(server.edit_file(path=str(self.py_file), old_text="return x + 1", new_text="return (x +"))
        self.assertIn("Python 语法校验失败", bad_py)
        self.assertIn("return x + 1", self.py_file.read_text(encoding="utf-8"))

        # 1b. Python 空字节 \x00 拒写
        ok_null, err_null = hooks_engine.run_pre_write_syntax_gate(self.py_file, "x = 1\x00\n")
        self.assertFalse(ok_null)
        self.assertIn("Python 语法校验失败", err_null)

        # 2. JSON 语法错误 & 空 JSON 文件拒写
        json_f = self.root / "cfg.json"
        bad_json = _run(server.write_file(path=str(json_f), content='{"a": 1, }', overwrite=True))
        self.assertIn("JSON 语法校验失败", bad_json)
        self.assertFalse(json_f.exists())

        empty_json = _run(server.write_file(path=str(json_f), content="", overwrite=True))
        self.assertIn("JSON 语法校验失败", empty_json)
        self.assertFalse(json_f.exists())

        # 3. JS 语法错误拒写（仅当本机有 node）
        if shutil.which("node"):
            js_f = self.root / "demo.mjs"
            bad_js = _run(server.write_file(path=str(js_f), content="function broken( { return 1; }", overwrite=True))
            self.assertIn("JS 语法校验失败", bad_js)
            self.assertFalse(js_f.exists())

        # 4. 自定义 MCP_AUTO_VERIFY_CMD 拒写
        cmd = f'{sys.executable} -c "import sys; sys.exit(1)" {{file}}'
        with mock.patch.dict(os.environ, {"MCP_AUTO_VERIFY_CMD": cmd}):
            bad_custom = _run(server.write_file(path=str(self.root / "custom.txt"), content="hello\n", overwrite=True))
        self.assertIn("自定义校验失败", bad_custom)
        self.assertFalse((self.root / "custom.txt").exists())

    def test_sibling_radar_on_read_edit_batch_and_visibility_modifiers(self):
        # 支持 Swift/TS 可见性与导出修饰符提取
        syms = orch_radar.extract_changed_symbols_from_diff(
            [
                "+public func renderBadge(count: Int) -> String {",
                "+export async function fetchOrders(id: string) {",
            ]
        )
        self.assertIn("renderBadge", syms)
        self.assertIn("fetchOrders", syms)

        # 初始化一个临时 Git 仓库 + .web-ai-memory 踩坑卡片
        subprocess.run(["git", "init"], cwd=str(self.root), capture_output=True, check=True)
        caller = self.root / "caller.py"
        caller.write_text("from app import compute_total\nres = compute_total(42)\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py", "caller.py"], cwd=str(self.root), capture_output=True, check=True)

        mem_dir = self.root / ".web-ai-memory"
        mem_dir.mkdir(exist_ok=True)
        (mem_dir / "pitfall_compute.md").write_text(
            "---\ntitle: compute_total 溢出踩坑\ncategory: pitfall\ntags: [compute_total, app]\n---\n注意不要传入 None。\n",
            encoding="utf-8",
        )

        # read_file(symbol=...) 顺带附带跨文件调用点与踩坑提醒
        out = _run(server.read_file(path=str(self.py_file), symbol="compute_total"))
        self.assertIn("同源雷达", out)
        self.assertIn("caller.py:2", out)
        self.assertIn("踩坑记忆匹配", out)
        self.assertIn("compute_total 溢出踩坑", out)

        # edit_file 修改函数签名也会触发同源雷达
        _run(server.read_file(path=str(self.py_file)))
        edit_out = _run(
            server.edit_file(
                path=str(self.py_file),
                old_text="def compute_total(x):",
                new_text="def compute_total(x, bias=0):",
            )
        )
        self.assertIn("同源雷达", edit_out)
        self.assertIn("caller.py:2", edit_out)

    def test_anti_thrash_reverts_to_plan_on_rework_or_test_failures(self):
        _run(server.read_file(path=str(self.py_file)))
        self._enter_execute_via_plan([self.py_file])

        # 同文件连续修改 3 次（返工 2 次 >= 默认阈值 2），中间无重新 read_file/search_files
        _run(server.edit_file(path=str(self.py_file), old_text="return x + 1", new_text="return x + 2"))
        _run(server.edit_file(path=str(self.py_file), old_text="return x + 2", new_text="return x + 3"))
        third = _run(server.edit_file(path=str(self.py_file), old_text="return x + 3", new_text="return x + 4"))
        self.assertIn("防死磕触发", third)
        self.assertEqual(orch_guard.get_session_snapshot(self._scope_sid())["phase"], "PLAN")

        # 触发防死磕后，哪怕是 1 行小改动也不走快车道，必须重新提交方案
        blocked_after = _run(server.edit_file(path=str(self.py_file), old_text="return x + 4", new_text="return x + 5"))
        self.assertIn("请先提交方案", blocked_after)

        # 测试连挂 >= 2 次也自动退回 PLAN 态
        self._enter_execute_via_plan([self.py_file])
        scope_sid = self._scope_sid()
        orch_guard.record_command_result(scope_sid, "pytest -q", 1)
        self.assertEqual(orch_guard.get_session_snapshot(scope_sid)["phase"], "EXECUTE")
        msg2 = orch_guard.record_command_result(scope_sid, "pytest -q", 1)
        self.assertIn("防死磕触发", msg2)
        self.assertEqual(orch_guard.get_session_snapshot(scope_sid)["phase"], "PLAN")

    def test_commit_detection_test_forgery_and_parallel_command_paths(self):
        # 1. git commit 绕过变体检测
        self.assertTrue(orch_guard._is_git_commit_command('git commit -m "--dry-run"'))
        self.assertTrue(orch_guard._is_git_commit_command('git commit -m -h'))
        self.assertFalse(orch_guard._is_git_commit_command('git commit --dry-run -m "ok"'))
        self.assertFalse(orch_guard._is_git_commit_command('git commit --help'))
        self.assertTrue(orch_guard._is_git_commit_command('env FOO=1 git -C /tmp commit -m hi'))
        self.assertTrue(orch_guard._is_git_commit_command('(git commit -m hi)'))
        self.assertTrue(orch_guard._is_git_commit_command('echo $(git commit -m hi)'))
        self.assertTrue(orch_guard._is_git_commit_command('sh -c "git commit -m hi"'))

        # 2. 测试命令伪造防护
        self.assertFalse(orch_guard._is_test_command('echo "pytest"'))
        self.assertFalse(orch_guard._is_test_command('pytest --help'))
        is_t, can_pass = orch_guard._analyze_test_command('pytest || true')
        self.assertTrue(is_t)
        self.assertFalse(can_pass)
        is_t2, can_pass2 = orch_guard._analyze_test_command('pytest; true')
        self.assertTrue(is_t2)
        self.assertFalse(can_pass2)
        is_t3, can_pass3 = orch_guard._analyze_test_command('true || pytest')
        self.assertTrue(is_t3)
        self.assertFalse(can_pass3)

        # 3. 干净会话下 batch_edit_and_verify 企图在改代码后直接 git commit 必须在前置阶段即拦截
        _run(server.read_file(path=str(self.py_file)))
        blk_clean_edit_commit = _run(
            server.edit_file(
                path=str(self.py_file),
                old_text="return x + 1",
                new_text="return x + 8",
                verify_command='git commit -m "clean_sneaky"',
                verify_cwd=str(self.root),
            )
        )
        self.assertIn("提交门禁拦截", blk_clean_edit_commit)
        self.assertIn("return x + 1", self.py_file.read_text(encoding="utf-8"))

        # 4. 写入代码后，batch_run_commands / start_background_command / batch_edit_and_verify 均受提交门禁约束
        _run(server.edit_file(path=str(self.py_file), old_text="return x + 1", new_text="return x + 2"))
        # 伪造 pytest || true 或 true || pytest 退出码 0 不会将 tests_status 置为 passed
        orch_guard.record_command_result("default", "pytest || true", 0)
        orch_guard.record_command_result("default", "true || pytest", 0)
        self.assertEqual(orch_guard.get_session_snapshot("default")["tests_status"], "not_run")

        blk_batch = _run(server.run_command(commands=['git commit -m "batch"'], cwd=str(self.root)))
        self.assertIn("提交门禁拦截", blk_batch)

        # 单次 bypass_commit 不得同时放行同一批次内的多条 git commit
        _run(server.work_gate(action="bypass_commit", reason="单次放行测试"))
        blk_two_commits = _run(
            server.run_command(
                commands=['git commit -m "first"', 'git commit -m "second"'],
                cwd=str(self.root),
            )
        )
        self.assertIn("提交门禁拦截", blk_two_commits)
        # 确认因前置拦截未被误消费，仍有放行权
        scope_sid = self._scope_sid()
        self.assertTrue(orch_guard.get_session_snapshot(scope_sid)["has_commit_bypass"])
        orch_guard.consume_commit_bypass(scope_sid, 'git commit -m "clear"')

        blk_bg = _run(server.run_command(command='git commit -m "bg"', cwd=str(self.root), background=True))
        self.assertIn("提交门禁拦截", blk_bg)

        blk_edit_ver = _run(
            server.edit_file(
                path=str(self.py_file),
                old_text="return x + 2",
                new_text="return x + 3",
                verify_command='git commit -m "sneaky"',
                verify_cwd=str(self.root),
            )
        )
        self.assertIn("提交门禁拦截", blk_edit_ver)
        # 确认未被修改
        self.assertIn("return x + 2", self.py_file.read_text(encoding="utf-8"))

        # 4. batch_edit_and_verify 回滚后自动恢复未改状态（先确认无回滚时会记脏，再确认回滚后归零）
        orch_guard.reset_all_sessions()
        _run(server.read_file(path=str(self.py_file)))
        scope_sid = self._scope_sid()
        rb_res = _run(
            server.edit_file(
                path=str(self.py_file),
                old_text="return x + 2",
                new_text="return x + 99",
                verify_command=f'{sys.executable} -c "import sys; sys.exit(1)"',
                verify_cwd=str(self.root),
                rollback_on_verify_fail=True,
            )
        )
        self.assertIn("自动回滚", rb_res)
        self.assertEqual(orch_guard.get_session_snapshot(scope_sid)["modified_code_files_count"], 0)

    def test_action_rules_commit_reset_modes_and_work_gate_permissions(self):
        # 1. 编辑 UI 文件触发一次性视觉验收规则提醒，第二次覆写成功且不重复提醒
        ui_file = self.root / "View.swift"
        out1 = _run(server.write_file(path=str(ui_file), content="struct View {}\n", overwrite=True))
        self.assertIn("即时规则提醒", out1)
        self.assertIn("视觉验收", out1)
        out2 = _run(server.write_file(path=str(ui_file), content="struct View { let x = 1 }\n", overwrite=True))
        self.assertIn("已写入文件", out2)
        self.assertNotIn("即时规则提醒", out2)

        # git -C <dir> commit 也能命中即时提交规则提醒
        git_rule = hooks_engine.match_action_rules("command", "git -C /tmp commit -m ok", "default")
        self.assertIn("git add -A", git_rule)

        # 2. work_gate(action='reset') 不得擦除未提交代码改动门禁
        reset_msg = _run(server.work_gate(action="reset"))
        self.assertIn("提交门禁记录已保留", reset_msg)
        self.assertEqual(orch_guard.get_session_snapshot(self._scope_sid())["modified_code_files_count"], 1)

        # 3. work_gate status 与非法 action 及 read_only 权限校验
        st_out = _run(server.work_gate(action="status"))
        self.assertIn("监工状态", st_out)
        bad_act = _run(server.work_gate(action="unknown_xyz"))
        self.assertIn("不支持的 action", bad_act)

        server.set_permission_mode("readonly")
        ro_err = _run(server.work_gate(action="bypass_commit", reason="try"))
        self.assertIn("只读", ro_err)
        server.set_permission_mode("full")

        # 4. 应急放行 + 提交成功后状态清零
        bp = _run(server.work_gate(action="bypass_commit", reason="紧急热修复"))
        self.assertIn("单次 git commit 应急放行", bp)
        passed_gate = _run(server.run_command(command='git commit -m "hotfix"', cwd=str(self.root)))
        self.assertNotIn("提交门禁拦截", passed_gate)
        self.assertIn("应急放行", passed_gate)

        # 第二次重新拦截；单测通过 + 独立审查通过 -> 放行；git commit rc=0 清空未提交计数
        blocked_again = _run(server.run_command(command='git commit -m "second"', cwd=str(self.root)))
        self.assertIn("提交门禁拦截", blocked_again)
        scope_sid = self._scope_sid()
        self.assertEqual(orch_guard.get_session_snapshot(scope_sid)["modified_code_files_count"], 1)
        orch_guard.record_command_result(scope_sid, "python3 -m unittest discover -s tests", 0)
        _run(server.work_gate(action="mark_review", passed=True, summary="0 Blocker / 0 Medium / 0 Minor"))
        orch_guard.record_command_result(scope_sid, 'git commit -m "done"', 0)
        self.assertEqual(orch_guard.get_session_snapshot(scope_sid)["modified_code_files_count"], 0)

        # 5. warn / off 模式兼容
        orch_guard.reset_all_sessions()
        with mock.patch.dict(os.environ, {"MCP_ORCHESTRATOR_MODE": "warn"}):
            warn_edit = _run(server.edit_file(path=str(self.py_file), old_text="return x + 1", new_text="return x + 5"))
            self.assertIn("已修改文件", warn_edit)
            self.assertIn("监工提醒", warn_edit)
        with mock.patch.dict(os.environ, {"MCP_ORCHESTRATOR_MODE": "off"}):
            off_edit = _run(server.edit_file(path=str(self.other_file), old_text="VALUE = 1", new_text="VALUE = 9"))
            self.assertIn("已修改文件", off_edit)
            self.assertNotIn("[Gate:", off_edit)

    def test_stateless_http_session_continuity(self):
        """v2.4.4 回归：无 mcp-session-id 的无状态 HTTP 请求跨次调用保持稳定会话，不丢失已读/搜索/计划状态。"""
        from types import SimpleNamespace

        def _make_ctx(headers=None, client_name=""):
            cinfo = SimpleNamespace(name=client_name) if client_name else None
            cparams = SimpleNamespace(clientInfo=cinfo) if cinfo else None
            return SimpleNamespace(
                headers=headers or {},
                session=SimpleNamespace(client_params=cparams),
            )

        # 1. 无 mcp-session-id 时，不同 ctx.session 实例映射到同一稳定 sid
        sid1, cname1 = server._extract_session_info(_make_ctx())
        sid2, cname2 = server._extract_session_info(_make_ctx())
        self.assertEqual(sid1, "default")
        self.assertEqual(sid1, sid2)
        self.assertEqual(cname1, "")
        self.assertEqual(cname2, "")

        # 带 client_name 时，映射到稳定 client:<name> 且不同客户端互相隔离
        sid_g1, cname_g = server._extract_session_info(_make_ctx(client_name="gemini-web"))
        sid_g2, _ = server._extract_session_info(_make_ctx(client_name="gemini-web"))
        sid_c, _ = server._extract_session_info(_make_ctx(client_name="claude-web"))
        self.assertEqual(sid_g1, "client:gemini-web")
        self.assertEqual(sid_g1, sid_g2)
        self.assertEqual(cname_g, "gemini-web")
        self.assertNotEqual(sid_g1, sid_c)

        # 有 mcp-session-id 请求头时，严格保留多会话隔离
        sid_h1, _ = server._extract_session_info(_make_ctx(headers={"Mcp-Session-Id": "abc-123"}))
        sid_h2, _ = server._extract_session_info(_make_ctx(headers={"mcp-session-id": "xyz-789"}))
        self.assertEqual(sid_h1, "abc-123")
        self.assertEqual(sid_h2, "xyz-789")

        # 2. 端到端无状态工具流：每次调用传入全新 ctx.session 实例，仍能连贯通过 read -> search -> submit_plan -> edit
        orch_guard.reset_all_sessions()
        _run(server.read_file(path=str(self.py_file), ctx=_make_ctx()))
        _run(server.read_file(path=str(self.other_file), ctx=_make_ctx()))
        _run(server.search_files(query="VALUE", path=str(self.root), ctx=_make_ctx()))

        with mock.patch.dict(os.environ, {"MCP_REDTEAM_ENABLED": "0"}):
            plan_out = _run(
                server.work_gate(
                    action="submit_plan",
                    goal="跨无状态调用更新两个文件",
                    current_state="已读取 sample.py 与 other.py 并搜索 VALUE",
                    alternatives="方案A 直接修改两处；方案B 抽取配置常量。选方案A 最小改动",
                    sibling_scan="已全局检索 VALUE，仅 other.py 一处定义",
                    planned_files=[str(self.py_file), str(self.other_file)],
                    verify_plan="运行单元测试验证返回值",
                    ctx=_make_ctx(),
                )
            )
        self.assertIn("EXECUTE", plan_out)
        self.assertNotIn("尚未阅读", plan_out)
        self.assertNotIn("尚未调用 search_files", plan_out)

        edit_out = _run(
            server.edit_file(
                path=str(self.other_file),
                old_text="VALUE = 1",
                new_text="VALUE = 42",
                ctx=_make_ctx(),
            )
        )
        self.assertIn("已修改文件", edit_out)

    def test_multi_window_project_scope_isolation(self):
        """回归：无 mcp-session-id 的多个平行窗口操作不同项目时，门禁状态/心跳/提交卡口/后台单测互不串台。"""
        proj_a = self.root / "proj_alpha"
        proj_b = self.root / "proj_beta"
        (proj_a / ".git").mkdir(parents=True)
        (proj_a / "frontend").mkdir(parents=True)
        (proj_a / "frontend" / "package.json").write_text('{"name":"fe"}\n', encoding="utf-8")
        a_py = proj_a / "core.py"
        a_fe = proj_a / "frontend" / "index.js"
        a_py.write_text("X = 1\n", encoding="utf-8")
        a_fe.write_text("export const v = 1;\n", encoding="utf-8")

        proj_b.mkdir(parents=True)
        (proj_b / "pyproject.toml").write_text('[project]\nname="beta"\n', encoding="utf-8")
        b_py = proj_b / "service.py"
        b_py.write_text("Y = 1\n", encoding="utf-8")

        # 1. Monorepo VCS 根优先：proj_alpha/.git 下的 frontend/package.json 仍归入 proj_alpha
        self.assertEqual(server._resolve_project_scope(a_fe), proj_a.resolve())
        self.assertEqual(server._resolve_project_scope(a_py), proj_a.resolve())
        self.assertEqual(server._resolve_project_scope(b_py), proj_b.resolve())

        # 2. 窗口 A 在 proj_alpha 读、搜、提交方案并改代码
        _run(server.read_file(path=str(a_py)))
        _run(server.read_file(path=str(a_fe)))
        _run(server.search_files(query="X", path=str(proj_a)))
        with mock.patch.dict(os.environ, {"MCP_REDTEAM_ENABLED": "0"}):
            plan_a = _run(
                server.work_gate(
                    action="submit_plan",
                    goal="修改 alpha",
                    current_state="已读 core.py 与 frontend/index.js",
                    alternatives="直接修改",
                    sibling_scan="已检索 X",
                    planned_files=[str(a_py), str(a_fe)],
                    verify_plan="unittest",
                )
            )
        self.assertIn("EXECUTE", plan_a)
        edit_a = _run(server.edit_file(path=str(a_py), old_text="X = 1", new_text="X = 2"))
        self.assertIn("[Gate: EXECUTE | proj_alpha | 已改 1 代码文件", edit_a)

        # 3. 窗口 B 在 proj_beta 仅做只读操作，绝不泄漏 proj_alpha 的 [Gate: ...] 心跳
        read_b = _run(server.read_file(path=str(b_py)))
        self.assertNotIn("[Gate:", read_b)

        status_b = _run(server.work_gate(action="status", cwd=str(proj_b)))
        self.assertIn("当前阶段：PLAN", status_b)
        self.assertIn("其中代码文件 0 个", status_b)
        self.assertIn("proj_alpha(EXECUTE, 已改 1 代码文件)", status_b)

        # 4. proj_beta 执行 git commit --dry-run / 模拟提交门禁不被 proj_alpha 脏文件拦截；proj_alpha 仍被拦截
        commit_a_blocked = _run(server.run_command(command="git commit -m test", cwd=str(proj_a)))
        self.assertIn("提交门禁拦截", commit_a_blocked)

        commit_b_res = _run(server.run_command(command="git commit -m test", cwd=str(proj_b)))
        self.assertNotIn("提交门禁拦截", commit_b_res)

        # 5. 批量并行命令按各自 workdir 更新各自作用域，且后台单测完成后精准更新 proj_alpha 的 tests_status
        batch_res = _run(
            server.run_command(
                commands=[
                    {"command": "python3 -m unittest --help", "cwd": str(proj_b)},
                ]
            )
        )
        self.assertNotIn("proj_alpha", batch_res)

        (proj_a / "test_ok.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
            encoding="utf-8",
        )

        async def _bg_flow():
            bg_start = await server.start_background_command(
                command="python3 -m unittest test_ok",
                cwd=str(proj_a),
            )
            self.assertIn("已启动后台任务", bg_start)
            import re as _re
            m_jid = _re.search(r"bg-[0-9a-f]+", bg_start)
            self.assertIsNotNone(m_jid)
            jid = m_jid.group(0)
            wait_res = await server.wait_background_job(job_id=jid, timeout_seconds=15)
            self.assertIn("finished", wait_res)
            server._BG_JOBS.pop(jid, None)

        _run(_bg_flow())

        scope_a_sid = server._scope_sid_for_path("default", proj_a, remember=False)
        scope_b_sid = server._scope_sid_for_path("default", proj_b, remember=False)
        self.assertEqual(orch_guard.get_session_snapshot(scope_a_sid)["tests_status"], "passed")
        self.assertEqual(orch_guard.get_session_snapshot(scope_b_sid)["tests_status"], "not_run")

        # 6. 在 proj_alpha 登记审查通过后，提交门禁放行（用 true 模拟或 mark_review 状态检查）
        mark_a = _run(server.work_gate(action="mark_review", passed=True, summary="0 issues", cwd=str(proj_a)))
        self.assertIn("已登记独立审查通过", mark_a)
        ok_a, _ = orch_guard.check_before_command(scope_a_sid, "git commit -m ok")
        self.assertTrue(ok_a)

    def test_cross_project_edge_cases_and_eviction(self):
        """回归：覆盖跨项目 batch_edit/batch_run/verify 回滚/git -C/cd/批量 search/promoted 后台任务/跨项目 submit_plan/非变更快照与脏态保活驱逐。"""
        proj_a = self.root / "edge_alpha"
        proj_b = self.root / "edge_beta"
        (proj_a / ".git").mkdir(parents=True)
        (proj_b / ".git").mkdir(parents=True)
        a_file = proj_a / "a.py"
        b_file = proj_b / "b.py"
        a_file.write_text("A = 1\n", encoding="utf-8")
        b_file.write_text("B = 1\n", encoding="utf-8")

        scope_a_sid = server._scope_sid_for_path("default", proj_a, remember=False)
        scope_b_sid = server._scope_sid_for_path("default", proj_b, remember=False)

        # 1. get_session_snapshot 对不存在的会话是只读的，不插入空白条目
        missing_sid = "default::proj:/nonexistent_never_created"
        snap_missing = orch_guard.get_session_snapshot(missing_sid)
        self.assertEqual(snap_missing["phase"], "PLAN")
        self.assertNotIn(missing_sid, orch_guard._SESSIONS)

        # 2. batch search_files(queries=[...]) 顶层 path="" 时按各自 query path 记账
        _run(
            server.search_files(
                queries=[
                    {"query": "A =", "path": str(proj_a)},
                    {"query": "B =", "path": str(proj_b)},
                ]
            )
        )
        self.assertGreaterEqual(orch_guard.get_session_snapshot(scope_a_sid)["searched_queries_count"], 1)
        self.assertGreaterEqual(orch_guard.get_session_snapshot(scope_b_sid)["searched_queries_count"], 1)

        # 3. work_gate(submit_plan) 拒绝跨项目 planned_files；同项目相对路径结合 cwd 正确解析
        _run(server.read_file(path=str(a_file)))
        _run(server.read_file(path=str(b_file)))
        cross_plan = _run(
            server.work_gate(
                action="submit_plan",
                goal="跨项目计划测试",
                current_state="已读 a.py 与 b.py",
                alternatives="直接改",
                sibling_scan="已检索",
                planned_files=[str(a_file), str(b_file)],
                verify_plan="unittest",
                cwd=str(proj_a),
            )
        )
        self.assertIn("跨多个项目目录", cross_plan)

        with mock.patch.dict(os.environ, {"MCP_REDTEAM_ENABLED": "0"}):
            rel_plan = _run(
                server.work_gate(
                    action="submit_plan",
                    goal="单项目相对路径计划",
                    current_state="已读 a.py",
                    alternatives="直接改",
                    sibling_scan="已检索",
                    planned_files=["a.py"],
                    verify_plan="unittest",
                    cwd=str(proj_a),
                )
            )
        self.assertIn("EXECUTE", rel_plan)
        self.assertIn("edge_alpha", rel_plan)

        # 4. 跨项目批量 edit_file(edits=[a_file, b_file]) 分别向两个项目作用域记账
        cross_edit = _run(
            server.edit_file(
                edits=[
                    {"path": str(a_file), "old_text": "A = 1", "new_text": "A = 2"},
                    {"path": str(b_file), "old_text": "B = 1", "new_text": "B = 2"},
                ]
            )
        )
        self.assertIn("批量原子修改完成", cross_edit)
        self.assertEqual(orch_guard.get_session_snapshot(scope_a_sid)["modified_code_files_count"], 1)
        self.assertEqual(orch_guard.get_session_snapshot(scope_b_sid)["modified_code_files_count"], 1)

        # 5. git -C <proj_a> commit 与 cd <proj_a> && python3 -m unittest -c 从 proj_b 发起时仅精准命中 proj_a，不污染 proj_b
        git_c_blk = _run(server.run_command(command=f'git -C "{proj_a}" commit -m test', cwd=str(proj_b)))
        self.assertIn("提交门禁拦截", git_c_blk)

        (proj_a / "test_ok.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
            encoding="utf-8",
        )
        cd_test_res = _run(server.run_command(command=f'echo hi && cd "{proj_a}" && python3 -m unittest test_ok', cwd=str(proj_b)))
        self.assertIn("退出码：0", cd_test_res)
        self.assertEqual(orch_guard.get_session_snapshot(scope_a_sid)["tests_status"], "passed")
        self.assertEqual(orch_guard.get_session_snapshot(scope_b_sid)["tests_status"], "not_run")
        self.assertEqual(orch_guard.get_session_snapshot(scope_a_sid)["modified_code_files_count"], 1)

        # 5b. 对抗测试：子 shell cd / 不存在目录 cd || / --git-dir / GIT_DIR / 链式多 -C 均无法绕过 proj_b 提交门禁
        subshell_blk = _run(
            server.run_command(command=f'(cd "{proj_a}" && true) && git commit -m sneaky', cwd=str(proj_b))
        )
        self.assertIn("提交门禁拦截", subshell_blk)
        or_cd_blk = _run(
            server.run_command(command='cd /nonexistent_dir_xyz_999 || git commit -m sneaky', cwd=str(proj_b))
        )
        self.assertIn("提交门禁拦截", or_cd_blk)
        git_dir_flag_blk = _run(
            server.run_command(command=f'git --git-dir="{proj_b}/.git" commit -m sneaky', cwd=str(proj_a))
        )
        self.assertIn("提交门禁拦截", git_dir_flag_blk)
        git_dir_env_blk = _run(
            server.run_command(command=f'GIT_DIR="{proj_b}/.git" git commit -m sneaky', cwd=str(proj_a))
        )
        self.assertIn("提交门禁拦截", git_dir_env_blk)
        chained_c_blk = _run(
            server.run_command(command=f'git -C "{self.root}" -C edge_beta commit -m sneaky', cwd=str(proj_a))
        )
        self.assertIn("提交门禁拦截", chained_c_blk)
        # 管道 / 后台 / 条件 cd / 前置命令替换 / 外层包装器 + GIT_DIR 均无法绕过 proj_b 提交门禁
        pipe_cd_blk = _run(
            server.run_command(command=f'cd "{proj_a}" | git commit -m sneaky', cwd=str(proj_b))
        )
        self.assertIn("提交门禁拦截", pipe_cd_blk)
        bg_cd_blk = _run(
            server.run_command(command=f'cd "{proj_a}" & git commit -m sneaky', cwd=str(proj_b))
        )
        self.assertIn("提交门禁拦截", bg_cd_blk)
        cond_and_cd_blk = _run(
            server.run_command(command=f'false && cd "{proj_a}"; git commit -m sneaky', cwd=str(proj_b))
        )
        self.assertIn("提交门禁拦截", cond_and_cd_blk)
        cond_or_cd_blk = _run(
            server.run_command(command=f'true || cd "{proj_a}"; git commit -m sneaky', cwd=str(proj_b))
        )
        self.assertIn("提交门禁拦截", cond_or_cd_blk)
        subst_before_cd_blk = _run(
            server.run_command(command=f'echo "$(git commit -m sneaky)" && cd "{proj_a}"', cwd=str(proj_b))
        )
        self.assertIn("提交门禁拦截", subst_before_cd_blk)
        bt_before_cd_blk = _run(
            server.run_command(command=f'echo `git commit -m sneaky` && cd "{proj_a}"', cwd=str(proj_b))
        )
        self.assertIn("提交门禁拦截", bt_before_cd_blk)
        wrapped_git_dir_blk = _run(
            server.run_command(
                command=f'timeout 10 env GIT_DIR="{proj_b}/.git" git commit -m sneaky',
                cwd=str(proj_a),
            )
        )
        self.assertIn("提交门禁拦截", wrapped_git_dir_blk)

        # 5b-2. 真实 batch_run_commands 跨项目并行命令：仅在跑单测的项目更新 tests_status，另一项目保持 not_run
        orch_guard.record_command_result(scope_a_sid, "python3 -m unittest -c", 1)  # 先置 failed
        batch_test_res = _run(
            server.run_command(
                commands=[
                    {"command": "python3 -m unittest test_ok", "cwd": str(proj_a)},
                    {"command": "echo ok", "cwd": str(proj_b)},
                ]
            )
        )
        self.assertIn("批量并行命令完成", batch_test_res)
        self.assertEqual(orch_guard.get_session_snapshot(scope_a_sid)["tests_status"], "passed")
        self.assertEqual(orch_guard.get_session_snapshot(scope_b_sid)["tests_status"], "not_run")

        # 5c. 复合命令 git status && git -C <clean_proj_c> commit 从脏项目 proj_a 发起时，不误拦也不消耗 proj_a 的 bypass 或清空 proj_a 脏态
        proj_c = self.root / "edge_gamma"
        (proj_c / ".git").mkdir(parents=True)
        _run(server.work_gate(action="bypass_commit", reason="keep alpha bypass", cwd=str(proj_a)))
        mix_cmd_res = _run(
            server.run_command(command=f'git status && git -C "{proj_c}" commit -m clean', cwd=str(proj_a))
        )
        self.assertNotIn("提交门禁拦截", mix_cmd_res)
        self.assertEqual(orch_guard.get_session_snapshot(scope_a_sid)["modified_code_files_count"], 1)
        # 验证 proj_a 的 bypass 未被误消耗（再次 commit proj_a 仍可消耗）
        ok_bp, msg_bp = orch_guard.check_before_command(scope_a_sid, "git commit -m a")
        self.assertTrue(ok_bp)
        self.assertIn("应急放行", msg_bp)
        orch_guard.consume_commit_bypass(scope_a_sid, "git commit -m a")

        # 5d. 失败的工具调用不得污染 _LAST_GATE_SCOPE_BY_SID，也不得附带误导心跳
        server._remember_gate_scope("default", scope_a_sid)
        bad_wg = _run(server.work_gate(action="unknown_xyz", cwd=str(proj_b)))
        self.assertIn("不支持的 action", bad_wg)
        self.assertNotIn("[Gate:", bad_wg)
        self.assertEqual(server._get_last_gate_sid("default"), scope_a_sid)
        bad_edit = _run(server.edit_file(path=str(b_file), old_text="NO_SUCH_LINE", new_text="X"))
        self.assertIn("错误：", bad_edit)
        self.assertNotIn("[Gate:", bad_edit)
        self.assertEqual(server._get_last_gate_sid("default"), scope_a_sid)
        # 门禁/机械校验拒绝同样不得污染 _LAST_GATE_SCOPE_BY_SID
        proj_d = self.root / "edge_delta"
        (proj_d / ".git").mkdir(parents=True)
        d_file = proj_d / "d.py"
        d_file.write_text("D = 1\n", encoding="utf-8")
        rej_edit = _run(server.edit_file(path=str(d_file), old_text="D = 1", new_text="D = 2"))
        self.assertIn("先读后改", rej_edit)
        self.assertEqual(server._get_last_gate_sid("default"), scope_a_sid)
        rej_plan = _run(
            server.work_gate(
                action="submit_plan",
                goal="未读直接提交",
                current_state="x",
                alternatives="x",
                sibling_scan="x",
                planned_files=[str(d_file)],
                verify_plan="x",
                cwd=str(proj_d),
            )
        )
        self.assertIn("尚未阅读", rej_plan)
        self.assertEqual(server._get_last_gate_sid("default"), scope_a_sid)

        # 6. batch_run_commands 跨项目独立 bypass_commit：仅放行 edge_alpha，edge_beta 仍拦截
        _run(server.work_gate(action="bypass_commit", reason="alpha 应急", cwd=str(proj_a)))
        batch_blk = _run(
            server.run_command(
                commands=[
                    {"command": 'git commit -m "a"', "cwd": str(proj_a)},
                    {"command": 'git commit -m "b"', "cwd": str(proj_b)},
                ]
            )
        )
        self.assertIn("提交门禁拦截", batch_blk)
        # 预检在 proj_b 被拦截，proj_a 的 bypass 尚未消耗，再给 proj_b 单独放行后两条均通过预检
        _run(server.work_gate(action="bypass_commit", reason="beta 应急", cwd=str(proj_b)))
        batch_ok = _run(
            server.run_command(
                commands=[
                    {"command": 'git commit -m "a"', "cwd": str(proj_a)},
                    {"command": 'git commit -m "b"', "cwd": str(proj_b)},
                ]
            )
        )
        self.assertNotIn("提交门禁拦截", batch_ok)

        # 7. batch_edit_and_verify 当 verify_cwd(proj_b) 与被改文件(proj_a) 不同项目时，回滚后 proj_a 脏态精确恢复
        orch_guard.reset_all_sessions()
        _run(server.read_file(path=str(a_file)))
        rb_cross = _run(
            server.edit_file(
                path=str(a_file),
                old_text="A = 2",
                new_text="A = 99",
                verify_command=f'{sys.executable} -c "import sys; sys.exit(1)"',
                verify_cwd=str(proj_b),
                rollback_on_verify_fail=True,
            )
        )
        self.assertIn("自动回滚", rb_cross)
        self.assertEqual(orch_guard.get_session_snapshot(scope_a_sid)["modified_code_files_count"], 0)
        self.assertEqual(orch_guard.get_session_snapshot(scope_b_sid)["modified_code_files_count"], 0)

        # 8. _watch_promoted_bg_job 结束后仅按 test_gate_sids 更新对应项目作用域，绝不污染发起目录 proj_b
        async def _promoted_bg_check():
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-c", "import sys; sys.exit(0)",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            jid = "bg-testprom"
            done_ev = asyncio.Event()
            log_fp = tempfile.NamedTemporaryFile(mode="wb", delete=False)
            lp = log_fp.name
            stdout_task = asyncio.create_task(proc.stdout.read())
            stderr_task = asyncio.create_task(proc.stderr.read())
            server._BG_JOBS[jid] = {
                "job_id": jid,
                "session_id": "default",
                "gate_session_id": scope_a_sid,
                "commit_gate_sids": [],
                "test_gate_sids": [scope_a_sid],
                "command": f'cd "{proj_a}" && python3 -m unittest -c',
                "cwd": str(proj_b),
                "pid": proc.pid,
                "proc": proc,
                "log_path": lp,
                "interactive": False,
                "started_at": time.time(),
                "started_mono": time.monotonic(),
                "last_output_size": 0,
                "last_output_mono": time.monotonic(),
                "last_stall_warn_mono": 0.0,
                "notified_finished": False,
                "finished_at": None,
                "finished_mono": 0.0,
                "returncode": None,
                "done_event": done_ev,
            }
            try:
                await server._watch_promoted_bg_job(jid, stdout_task, stderr_task, log_fp)
                self.assertEqual(orch_guard.get_session_snapshot(scope_a_sid)["tests_status"], "passed")
                self.assertEqual(orch_guard.get_session_snapshot(scope_b_sid)["tests_status"], "not_run")
            finally:
                server._BG_JOBS.pop(jid, None)
                Path(lp).unlink(missing_ok=True)

        _run(_promoted_bg_check())

        # 9. _SESSIONS 满载驱逐优先淘汰干净 PLAN 会话，保留脏文件会话
        orch_guard.reset_all_sessions()
        dirty_sid = "default::proj:/dirty_keep"
        orch_guard.record_file_mutated(dirty_sid, [str(a_file)])
        self.assertEqual(orch_guard.get_session_snapshot(dirty_sid)["modified_code_files_count"], 1)
        with mock.patch.object(orch_guard, "_MAX_SESSIONS", 3):
            orch_guard.record_file_read("default::proj:/clean_1", str(b_file))
            orch_guard.record_file_read("default::proj:/clean_2", str(b_file))
            orch_guard.record_file_read("default::proj:/clean_3", str(b_file))
            self.assertIn(dirty_sid, orch_guard._SESSIONS)
            self.assertEqual(len(orch_guard._SESSIONS), 3)

        # 10. Round 4 回归：& / 管道子 shell / || 兜底 cd 提交门禁 + 条件 cd 禁止误记测试通过
        t_bg_cd = orch_guard.extract_command_scope_targets(f'true & cd "{proj_a}" && git commit -m bypass', proj_b)
        self.assertIn(proj_a.resolve(), t_bg_cd["commit_dirs"])

        t_pipe_sub = orch_guard.extract_command_scope_targets(f'echo hi | (cd "{proj_a}" && git commit -m bypass)', proj_b)
        self.assertIn(proj_a.resolve(), t_pipe_sub["commit_dirs"])

        t_or_true = orch_guard.extract_command_scope_targets(f'cd "{proj_a}" || true; git commit -m bypass', proj_b)
        self.assertIn(proj_a.resolve(), t_or_true["commit_dirs"])
        self.assertIn(proj_b.resolve(), t_or_true["commit_dirs"])

        t_or_and = orch_guard.extract_command_scope_targets(f'cd "{proj_a}" || echo nope && git commit -m bypass', proj_b)
        self.assertIn(proj_a.resolve(), t_or_and["commit_dirs"])
        self.assertIn(proj_b.resolve(), t_or_and["commit_dirs"])

        t_false_cd_semi = orch_guard.extract_command_scope_targets(
            f'false && cd "{proj_a}"; python3 -m unittest -c', proj_b
        )
        self.assertNotIn(proj_a.resolve(), t_false_cd_semi["test_dirs"])

        t_true_or_cd = orch_guard.extract_command_scope_targets(
            f'true || cd "{proj_a}" && python3 -m unittest -c', proj_b
        )
        self.assertNotIn(proj_a.resolve(), t_true_or_cd["test_dirs"])

        t_false_cd_chain_semi = orch_guard.extract_command_scope_targets(
            f'false && cd "{proj_a}" && echo ok; python3 -m unittest -c', proj_b
        )
        self.assertNotIn(proj_a.resolve(), t_false_cd_chain_semi["test_dirs"])

        # 10b. Round 5 回归：括号前操作符保留、多候选相对 cd 失败保底、裸 cd / cd -
        t_cd_pipe_paren = orch_guard.extract_command_scope_targets(
            f'cd "{proj_a}" | (git commit -m sneaky)', proj_b
        )
        self.assertIn(proj_b.resolve(), t_cd_pipe_paren["commit_dirs"])

        t_cd_bg_paren = orch_guard.extract_command_scope_targets(
            f'cd "{proj_a}" & (git commit -m sneaky)', proj_b
        )
        self.assertIn(proj_b.resolve(), t_cd_bg_paren["commit_dirs"])

        cmd_or_paren_test = f'true || (cd "{proj_a}" && python3 -m unittest -c)'
        t_or_paren_test = orch_guard.extract_command_scope_targets(cmd_or_paren_test, proj_b)
        self.assertNotIn(proj_a.resolve(), t_or_paren_test["test_dirs"])
        self.assertEqual(orch_guard._analyze_test_command(cmd_or_paren_test), (True, False))

        self.assertEqual(
            orch_guard._analyze_test_command("(python3 -m unittest -c && true) || true"),
            (True, False),
        )

        sub_a = proj_a / "sub"
        sub_a.mkdir(exist_ok=True)
        t_multi_rel_cd = orch_guard.extract_command_scope_targets(
            f'false && cd "{proj_a}"; cd sub; git commit -m sneaky', proj_b
        )
        self.assertIn(proj_b.resolve(), t_multi_rel_cd["commit_dirs"])
        self.assertIn(sub_a.resolve(), t_multi_rel_cd["commit_dirs"])

        t_bare_cd_test = orch_guard.extract_command_scope_targets("cd && python3 -m unittest -c", proj_a)
        self.assertNotIn(proj_a.resolve(), t_bare_cd_test["test_dirs"])

        t_cd_dash_commit = orch_guard.extract_command_scope_targets(
            f'cd "{proj_a}" && cd - && git commit -m sneaky', proj_b
        )
        self.assertIn(proj_b.resolve(), t_cd_dash_commit["commit_dirs"])

        # 10c. Round 6 回归：无空格括号粘连、链式下游掩盖测试退出码、跨失败/条件 cd 的多步 cd -
        self.assertEqual(orch_guard._analyze_test_command("(python3 -m unittest -c)||true"), (True, False))
        self.assertEqual(orch_guard._analyze_test_command("(python3 -m unittest -c);true"), (True, False))
        self.assertEqual(
            orch_guard._analyze_test_command(f'true||(cd "{proj_a}" && python3 -m unittest -c)'),
            (True, False),
        )
        self.assertEqual(orch_guard._analyze_test_command("python3 -m unittest -c && true || true"), (True, False))
        self.assertEqual(orch_guard._analyze_test_command("python3 -m unittest -c && echo ok; true"), (True, False))
        self.assertEqual(
            orch_guard._analyze_test_command("(python3 -m unittest -c && true) && echo ok || true"),
            (True, False),
        )

        cmd_nospace_semi = f'(cd "{proj_a}");git commit -m sneaky'
        self.assertTrue(orch_guard._is_git_commit_command(cmd_nospace_semi))
        self.assertIn(proj_b.resolve(), orch_guard.extract_command_scope_targets(cmd_nospace_semi, proj_b)["commit_dirs"])

        cmd_nospace_pipe = f'cd "{proj_a}"|(git commit -m sneaky)'
        self.assertTrue(orch_guard._is_git_commit_command(cmd_nospace_pipe))
        self.assertIn(proj_b.resolve(), orch_guard.extract_command_scope_targets(cmd_nospace_pipe, proj_b)["commit_dirs"])

        proj_c = proj_a.parent / "proj_c"
        proj_c.mkdir(exist_ok=True)
        t_cd_dash_after_fail = orch_guard.extract_command_scope_targets(
            f'cd "{proj_a}"; cd "{proj_c}"; cd /nonexistent_dir_xyz; cd - && git commit -m sneaky',
            proj_b,
        )
        self.assertIn(proj_a.resolve(), t_cd_dash_after_fail["commit_dirs"])
        t_cd_dash_after_cond = orch_guard.extract_command_scope_targets(
            f'cd "{proj_a}"; cd "{proj_c}"; false && cd "{proj_b}"; cd - && git commit -m sneaky',
            proj_b,
        )
        self.assertIn(proj_a.resolve(), t_cd_dash_after_cond["commit_dirs"])

        # 10d. Round 7 回归：重定向 2>&1 / &>/dev/null、尾部后台 &、嵌套引号/括号命令替换
        self.assertEqual(orch_guard._analyze_test_command("pytest -q 2>&1"), (True, True))
        self.assertEqual(orch_guard._analyze_test_command("python3 -m unittest discover 2>&1"), (True, True))
        self.assertEqual(orch_guard._analyze_test_command("pytest &>/dev/null"), (True, True))
        self.assertEqual(orch_guard._analyze_test_command("pytest &"), (True, False))
        self.assertEqual(orch_guard._analyze_test_command("(pytest &)"), (True, False))
        self.assertEqual(orch_guard._analyze_test_command("(pytest) &"), (True, False))

        t_cd_redir1 = orch_guard.extract_command_scope_targets(
            f'cd "{proj_a}" 2>&1 && git commit -m ok', proj_b
        )
        self.assertIn(proj_a.resolve(), t_cd_redir1["commit_dirs"])
        t_cd_redir2 = orch_guard.extract_command_scope_targets(
            f'cd "{proj_a}" &>/dev/null && git commit -m ok', proj_b
        )
        self.assertIn(proj_a.resolve(), t_cd_redir2["commit_dirs"])

        for subst_cmd in [
            "echo $(echo 'a' && git commit -m sneaky)",
            'echo "$(git commit -m "fix; bug")"',
            "echo $( (git commit -m sneaky) )",
            'echo $(git commit -m "(fix)")',
        ]:
            self.assertTrue(orch_guard._is_git_commit_command(subst_cmd), subst_cmd)
            self.assertIn(
                proj_b.resolve(),
                orch_guard.extract_command_scope_targets(subst_cmd, proj_b)["commit_dirs"],
                subst_cmd,
            )

        # 10e. Round 8 回归：引号/转义 '>'&、双引号内单引号+命令替换、无害字面量不误报、多行操作符、前置/插中重定向、subst 内 '#' 注释
        self.assertTrue(orch_guard._is_git_commit_command("echo '>'& git commit -m sneaky"))
        self.assertTrue(orch_guard._is_git_commit_command(r"echo \>& git commit -m sneaky"))
        self.assertEqual(orch_guard._analyze_test_command("pytest -k '>'&"), (True, False))

        cmd_dq_sq_subst = f'echo "don\'t $(cd "{proj_b}" && git commit -m sneaky)"'
        self.assertTrue(orch_guard._is_git_commit_command(cmd_dq_sq_subst))
        self.assertIn(
            proj_b.resolve(),
            orch_guard.extract_command_scope_targets(cmd_dq_sq_subst, proj_a)["commit_dirs"],
        )
        self.assertFalse(orch_guard._is_git_commit_command("echo '$(git commit -m not_executed)'"))
        self.assertFalse(orch_guard._is_git_commit_command(r'echo "\$(git commit -m not_executed)"'))

        self.assertEqual(orch_guard._analyze_test_command("(pytest &\n)"), (True, False))
        self.assertEqual(orch_guard._analyze_test_command("pytest &\n# comment"), (True, False))
        self.assertEqual(orch_guard._analyze_test_command("(pytest) &\n# comment"), (True, False))
        self.assertEqual(orch_guard._analyze_test_command("true ||\npytest"), (True, False))

        t_nl_bg = orch_guard.extract_command_scope_targets(
            f'cd "{proj_a}" &\ngit commit -m sneaky', proj_b
        )
        self.assertIn(proj_b.resolve(), t_nl_bg["commit_dirs"])
        t_nl_and = orch_guard.extract_command_scope_targets(
            f'false &&\ncd "{proj_a}"\ngit commit -m sneaky', proj_b
        )
        self.assertIn(proj_b.resolve(), t_nl_and["commit_dirs"])

        for redir_commit in [
            "2>&1 git commit -m sneaky",
            "&>/dev/null git commit -m sneaky",
            "git 2>&1 commit -m sneaky",
            "git &>/dev/null commit -m sneaky",
            "> /dev/null git commit -m sneaky",
        ]:
            self.assertTrue(orch_guard._is_git_commit_command(redir_commit), redir_commit)
        t_cd_mid_redir = orch_guard.extract_command_scope_targets(
            f'cd 2>&1 "{proj_a}" && git commit -m ok', proj_b
        )
        self.assertIn(proj_a.resolve(), t_cd_mid_redir["commit_dirs"])

        cmd_subst_comment = "echo $(# )\ngit commit -m sneaky)"
        self.assertTrue(orch_guard._is_git_commit_command(cmd_subst_comment))
        self.assertIn(
            proj_b.resolve(),
            orch_guard.extract_command_scope_targets(cmd_subst_comment, proj_b)["commit_dirs"],
        )

        # 10f. Round 9 回归：独立重定向段、引号/转义重定向目标、引号数字参数、>| 覆写符、嵌套/双引号反引号、双引号续行、subshell 后 # 注释
        self.assertEqual(orch_guard._analyze_test_command("pytest || >/dev/null"), (True, False))
        self.assertEqual(orch_guard._analyze_test_command("pytest; >/dev/null"), (True, False))
        self.assertEqual(orch_guard._analyze_test_command("pytest || >/dev/null && echo ok"), (True, False))
        self.assertEqual(orch_guard._analyze_test_command("(pytest) 2>&1 | cat"), (True, False))
        self.assertIn(
            proj_b.resolve(),
            orch_guard.extract_command_scope_targets(
                f'cd "{proj_a}" | >/dev/null && git commit -m sneaky', proj_b
            )["commit_dirs"],
        )
        self.assertIn(
            proj_b.resolve(),
            orch_guard.extract_command_scope_targets(
                f'cd "{proj_a}" & >/dev/null && git commit -m sneaky', proj_b
            )["commit_dirs"],
        )

        for r9_commit in [
            ">'>' git commit -m sneaky",
            r">\> git commit -m sneaky",
            "&>'>' git commit -m sneaky",
            'git --namespace "0">/dev/null commit -m sneaky',
            'git --namespace "">/dev/null commit -m sneaky',
            'echo $(echo `echo \\`git commit -m sneaky\\``)',
            'echo "`echo \\"\'\\" && git commit -m sneaky`"',
            '"gi\\\nt" commit -m sneaky',
            "echo $( (echo a)#)\ngit commit -m sneaky)",
        ]:
            self.assertTrue(orch_guard._is_git_commit_command(r9_commit), r9_commit)

        t_clobber_cd = orch_guard.extract_command_scope_targets(
            f'cd "{proj_a}" >|/dev/null && git commit -m sneaky', proj_b
        )
        self.assertIn(proj_a.resolve(), t_clobber_cd["commit_dirs"])

        # 10g. Round 10 回归：) 后含命令替换重定向再接管道、POSIX \<换行> 跨行操作符/续行、$(case ... in pat) ... ;; esac)
        self.assertEqual(orch_guard._analyze_test_command("(pytest) >$(echo /dev/null) | cat"), (True, False))
        self.assertEqual(orch_guard._analyze_test_command("(pytest) >`echo /dev/null` | cat"), (True, False))
        self.assertEqual(orch_guard._analyze_test_command("pytest && echo ok |\\\n| true"), (True, False))

        self.assertIn(
            proj_b.resolve(),
            orch_guard.extract_command_scope_targets(
                f'false &\\\n& cd "{proj_a}"; git commit -m sneaky', proj_b
            )["commit_dirs"],
        )
        self.assertIn(
            proj_a.resolve(),
            orch_guard.extract_command_scope_targets(
                f'cd "{proj_a}" >\\\n|/dev/null && git commit -m sneaky', proj_b
            )["commit_dirs"],
        )

        for r10_commit in [
            'echo "$\\\n(git commit -m sneaky)"',
            'echo "$( \\\n#)\ngit commit -m sneaky)"',
            'echo "$(case x in x) git commit -m sneaky ;; esac)"',
            'echo "$(case x in (x) git commit -m sneaky ;; esac)"',
        ]:
            self.assertTrue(orch_guard._is_git_commit_command(r10_commit), r10_commit)
            self.assertIn(
                proj_b.resolve(),
                orch_guard.extract_command_scope_targets(r10_commit, proj_b)["commit_dirs"],
                r10_commit,
            )

        # 10h. Round 11 回归：单遍续行/注释、subst_cmd_pos/case-subject、! (subshell) 取反、复合控制流 cd 与 POSIX here-document
        for r11_commit in [
            "# don't\necho \"$\\\n(git commit -m sneaky)\"",
            'echo "$\\\n(echo "x\'" && true)" && git commit -m sneaky',
            'echo "$(echo case)" && git commit -m sneaky',
            'echo "$(case x in x) echo esac ;; y) git commit -m sneaky ;; esac)"',
            'echo "$(case in in a) git commit -m sneaky ;; esac)"',
            'if true; then git commit -m sneaky; fi',
            '! git commit -m sneaky',
            "cat <<EOF > note.txt\ndon't forget\nEOF\ngit commit -m update",
            "cat <<-EOF\n\tdon't forget\n\tEOF\ngit commit -m update",
            "cat <<EOF\ndon't forget $(git commit -m sneaky)\nEOF",
        ]:
            self.assertTrue(orch_guard._is_git_commit_command(r11_commit), r11_commit)
            self.assertIn(
                proj_b.resolve(),
                orch_guard.extract_command_scope_targets(r11_commit, proj_b)["commit_dirs"],
                r11_commit,
            )

        # 引号包裹的 here-document 分隔符内 $(...) 不会执行，不应误报为 git commit
        self.assertFalse(
            orch_guard._is_git_commit_command("cat <<'EOF'\ndon't forget $(git commit -m fake)\nEOF")
        )

        # 取反子 shell 与取反测试均不得标记测试通过
        self.assertEqual(orch_guard._analyze_test_command("! (pytest)"), (True, False))
        self.assertEqual(
            orch_guard._analyze_test_command(f'! (cd "{proj_a}" && python3 -m unittest -c)'),
            (True, False),
        )
        self.assertEqual(orch_guard._analyze_test_command("! pytest"), (True, False))
        self.assertEqual(orch_guard._analyze_test_command('pytest && echo "$(echo case)"'), (True, True))

        # 复合控制流/函数定义/跨行条件 cd 不得覆盖脏项目 proj_b 或伪造跨项目测试通过
        for r11_cond_commit in [
            f'echo "$\\\n(echo "x\'" && true)" && false &\\\n& cd "{proj_a}"; git commit -m sneaky',
            f'case a in b) cd "{proj_a}" ;; esac; git commit -m sneaky',
            f'if false; then :; cd "{proj_a}"; fi; git commit -m sneaky',
            f'f() {{ :; cd "{proj_a}"; }}; git commit -m sneaky',
            f'false && {{ :; cd "{proj_a}"; }}; git commit -m sneaky',
        ]:
            t_r11 = orch_guard.extract_command_scope_targets(r11_cond_commit, proj_b)
            self.assertIn(proj_b.resolve(), t_r11["commit_dirs"], r11_cond_commit)

        t_r11_fake_test = orch_guard.extract_command_scope_targets(
            f'if false; then :; cd "{proj_a}"; fi; python3 -m unittest -c',
            proj_b,
        )
        self.assertNotIn(proj_a.resolve(), t_r11_fake_test["test_dirs"])

        # 10i. Round 12 回归：here-doc subst 归位、$() 内 here-doc、function f { ... }、f() (pytest)、管道花括号组、esac>/dev/null、子 shell 内 case
        t_hd_before_cd = orch_guard.extract_command_scope_targets(
            f'cat <<EOF; cd "{proj_a}"\n$(git commit -m sneaky)\nEOF',
            proj_b,
        )
        self.assertIn(proj_b.resolve(), t_hd_before_cd["commit_dirs"])

        t_hd_in_subshell = orch_guard.extract_command_scope_targets(
            f'(cd "{proj_b}" && cat <<EOF)\n$(git commit -m sneaky)\nEOF',
            proj_a,
        )
        self.assertIn(proj_b.resolve(), t_hd_in_subshell["commit_dirs"])

        for r12_commit in [
            'echo "$(cat <<EOF\n)\nEOF\ngit commit -m sneaky)"',
            'echo "$(case x in a) echo hi ;; esac>/dev/null)" && git commit -m sneaky',
            f'function f {{ cd "{proj_a}"; }}; git commit -m sneaky',
            f'{{ cd "{proj_a}"; }} | cat; git commit -m sneaky',
            f'{{ cd "{proj_a}"; }} & git commit -m sneaky',
        ]:
            self.assertTrue(orch_guard._is_git_commit_command(r12_commit), r12_commit)
            self.assertIn(
                proj_b.resolve(),
                orch_guard.extract_command_scope_targets(r12_commit, proj_b)["commit_dirs"],
                r12_commit,
            )

        for r12_masked_test in [
            'pytest && echo "$(case x in a) echo hi ;; esac>/dev/null)" || true',
            "f() (pytest)",
            "function f { pytest; }",
            "(case a in b) echo hi ;; esac && pytest) || true",
            "(case a in (b) echo hi ;; esac && pytest) || true",
            "! (case a in b) echo hi ;; esac && pytest)",
            "true || (case a in b) echo hi ;; esac && pytest)",
        ]:
            self.assertEqual(orch_guard._analyze_test_command(r12_masked_test), (True, False), r12_masked_test)

        # 10j. Round 13 回归：function 嵌套 {/case、管道嵌套花括号组、$() 内带引号元字符 here-doc 与跨 $() 清理、单段空 case a in esac
        for r13_commit in [
            f'function f {{ {{ echo a; }}; cd "{proj_a}"; }}; git commit -m x',
            f'(function f {{ case x in a) echo hi ;; esac; }}; cd "{proj_a}") && git commit -m x',
            f'{{ {{ cd "{proj_a}"; }}; }} | cat; git commit -m x',
            f'{{ function f {{ echo a; }}; cd "{proj_a}"; }} | cat; git commit -m x',
            "echo \"$(cat <<'E)F'\n)\nE)F\ngit commit -m x)\"",
            'echo "$(cat <<EOF)" && echo "$(\necho a)" && git commit -m x',
            f'(cd "{proj_a}" && case a in esac) && git commit -m x',
        ]:
            self.assertTrue(orch_guard._is_git_commit_command(r13_commit), r13_commit)
            self.assertIn(
                proj_b.resolve(),
                orch_guard.extract_command_scope_targets(r13_commit, proj_b)["commit_dirs"],
                r13_commit,
            )

        self.assertEqual(
            orch_guard._analyze_test_command("(function f { case x in a) echo hi ;; esac; }; pytest) || true"),
            (True, False),
        )

        # 11. Round 4 回归：work_gate submit_plan -> BLOCKED_NEED_USER 和 approve_plan -> EXECUTE 均正确更新 _LAST_GATE_SCOPE_BY_SID
        orch_guard.reset_all_sessions()
        server._LAST_GATE_SCOPE_BY_SID.clear()
        fake_block = {
            "ok": True,
            "account_id": "acct-1",
            "text": '{"verdict":"block","blockers":["需用户确认高风险变更"],"warnings":[]}',
        }
        with mock.patch("headless_resume.run_aistudio_web_task", return_value=fake_block):
            orch_guard.record_file_read(scope_a_sid, str(a_file))
            orch_guard.record_search(scope_a_sid, "A")
            res_blocked = _run(
                server.work_gate(
                    action="submit_plan",
                    cwd=str(proj_a),
                    goal="重构项目 A 核心逻辑",
                    current_state="已阅读 app.py 完整实现",
                    alternatives="方案一：原地修改；方案二：拆分模块并保留接口兼容",
                    sibling_scan="已全局搜索同源调用点，仅 proj_a/app.py 一处",
                    planned_files=[str(a_file)],
                    verify_plan="运行 unittest 校验",
                )
            )
            self.assertEqual(orch_guard.get_session_snapshot(scope_a_sid)["phase"], "BLOCKED_NEED_USER")
            self.assertNotIn("错误：", res_blocked)
            self.assertEqual(server._LAST_GATE_SCOPE_BY_SID.get("default"), scope_a_sid)
            server._LAST_GATE_SCOPE_BY_SID.clear()
            res_approved = _run(
                server.work_gate(
                    action="approve_plan",
                    cwd=str(proj_a),
                    reason="用户已确认放行",
                )
            )
            self.assertEqual(orch_guard.get_session_snapshot(scope_a_sid)["phase"], "EXECUTE")
            self.assertNotIn("错误：", res_approved)
            self.assertEqual(server._LAST_GATE_SCOPE_BY_SID.get("default"), scope_a_sid)

    def test_userscript_find_model_menu_option_strips_icons_and_blocks_subtitle_hijack(self):
        """回归：油猴脚本 findModelMenuOption 过滤 <mat-icon> 字形且绝不因副标题含目标词误切错模型。"""
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")
        js_path = REPO_ROOT / "scripts" / "gemini-mcp-auto-resume.user.js"
        harness = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const extract = (name) => {
  const idx = src.indexOf(`function ${name}(`);
  if (idx < 0) throw new Error('missing ' + name);
  let depth = 0, start = src.indexOf('{', idx);
  for (let i = start; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') { depth--; if (depth === 0) return src.slice(idx, i + 1); }
  }
  throw new Error('unclosed ' + name);
};
const ICON_CLASS_RE = /(?:^|\s)(?:mat-icon|material-icons|material-symbols|google-symbols|google-material-icons)/;
const MODEL_UPGRADE_RE = /(?:upgrade|subscribe|升级|订阅)/i;
const BLOCK_LINE_TAGS = new Set(['DIV','P','LI','H1','H2','H3','H4','H5','H6','SECTION','ARTICLE','HEADER','FOOTER']);
const isVisible = () => true;
const getComputedStyle = (el) => ({ display: (el && el._display) || 'inline', visibility: 'visible' });
const mkText = (v) => ({ nodeType: 3, nodeValue: v });
const mkEl = (tag, attrs = {}, children = []) => ({
  nodeType: 1,
  tagName: tag.toUpperCase(),
  className: attrs.className || '',
  _display: attrs._display || (BLOCK_LINE_TAGS.has(tag.toUpperCase()) ? 'block' : 'inline'),
  hidden: Boolean(attrs.hidden),
  disabled: Boolean(attrs.disabled),
  childNodes: children,
  getAttribute: (k) => (k in attrs ? attrs[k] : null),
});
let items = [];
const document = { querySelectorAll: () => items };
eval(extract('matchesModelName'));
eval(extract('getCleanButtonText'));
eval(extract('getCleanMenuLines'));
eval(extract('findModelMenuOption'));

// 场景 1：菜单项带 <mat-icon>auto_awesome</mat-icon> + 标题 Fast + 副标题含 Pro，且无真正的 Pro 项 -> 必须返回 null，绝不误点 Fast
const itemFastWithProSub = mkEl('button', { id: 'fast' }, [
  mkEl('mat-icon', { className: 'mat-icon' }, [mkText('auto_awesome')]),
  mkEl('div', {}, [mkText('Fast')]),
  mkEl('div', {}, [mkText('Best for Pro users on the go')]),
]);
items = [itemFastWithProSub];
if (findModelMenuOption('Pro') !== null) {
  throw new Error('subtitle falsely matched Pro');
}

// 场景 2：Angular Material 用 display:block 的 <span> 渲染标题行和副标题行，内部 inline <span> 拼标题 -> 绝不因副标题误匹配
const itemBlockSpan = mkEl('button', { id: 'fast-span' }, [
  mkEl('mat-icon', { className: 'mat-icon' }, [mkText('bolt')]),
  mkEl('span', { _display: 'block' }, [
    mkEl('span', { _display: 'inline' }, [mkText('Fast ')]),
    mkEl('span', { _display: 'inline' }, [mkText('2.5')]),
  ]),
  mkEl('span', { _display: 'block' }, [mkText('Great for Pro workflows')]),
]);
items = [itemBlockSpan];
if (findModelMenuOption('Pro') !== null) {
  throw new Error('block-span subtitle falsely matched Pro');
}
if (findModelMenuOption('Fast 2.5') !== itemBlockSpan) {
  throw new Error('inline-span title failed to match Fast 2.5');
}

// 场景 3：菜单项带 <mat-icon> + 标题 Pro + 副标题 -> 精准命中 Pro
const itemPro = mkEl('button', { id: 'pro' }, [
  mkEl('mat-icon', { className: 'mat-icon' }, [mkText('psychology')]),
  mkEl('span', { _display: 'block' }, [mkText('Pro')]),
  mkEl('span', { _display: 'block' }, [mkText('Complex reasoning')]),
]);
items = [itemFastWithProSub, itemBlockSpan, itemPro];
const picked = findModelMenuOption('Pro');
if (!picked || picked.getAttribute('id') !== 'pro') {
  throw new Error('failed to pick real Pro option');
}

// 场景 4：半屏 <gem-menu-item>（首行分类描述 + .sublabel 短模型名 + upsell 项）
const gemAlpha = mkEl('gem-menu-item', { id: 'gem-alpha', 'data-test-id': 'bard-mode-option-alpha' }, [
  mkEl('span', { _display: 'inline' }, [mkText('日常帮助')]),
  mkEl('div', { className: 'sublabel', _display: 'block' }, [mkText('4 Alpha')]),
]);
const gemBeta = mkEl('gem-menu-item', { id: 'gem-beta', 'data-test-id': 'bard-mode-option-beta' }, [
  mkEl('span', { _display: 'inline' }, [mkText('更深入的分析')]),
  mkEl('div', { className: 'sublabel', _display: 'block' }, [mkText('4 Beta')]),
]);
const gemUpsell = mkEl('gem-menu-item', { id: 'gem-upsell', 'data-test-id': 'bard-mode-option-upsell_MODE_CATEGORY_ULTRA' }, [
  mkEl('span', { _display: 'inline' }, [mkText('代码和复杂工作')]),
  mkEl('div', { className: 'sublabel', _display: 'block' }, [mkText('4 Gamma')]),
]);
items = [gemAlpha, gemBeta, gemUpsell];
if (findModelMenuOption('Pro') !== null) {
  throw new Error('gem-menu falsely matched Pro when absent');
}
const pickedBeta = findModelMenuOption('Beta');
if (!pickedBeta || pickedBeta.getAttribute('id') !== 'gem-beta') {
  throw new Error('gem-menu failed to match short sublabel Beta');
}
if (findModelMenuOption('Gamma') !== null) {
  throw new Error('gem-menu failed to skip upsell item');
}

// 场景 5：带小数点版本号的短 sublabel（如 3.1 Pro）应能正常命中，中文模式首行（如「快速」）副标题含 Pro 不得误命中
const gemVersioned = mkEl('gem-menu-item', { id: 'gem-ver', 'data-test-id': 'bard-mode-option-ver' }, [
  mkEl('span', { _display: 'inline' }, [mkText('更深入的分析')]),
  mkEl('div', { className: 'sublabel', _display: 'block' }, [mkText('3.1 Pro')]),
]);
const zhFastWithProSub = mkEl('button', { id: 'zh-fast' }, [
  mkEl('div', {}, [mkText('快速')]),
  mkEl('div', {}, [mkText('比 Pro 更轻量')]),
]);
items = [zhFastWithProSub];
if (findModelMenuOption('Pro') !== null) {
  throw new Error('zh fast subtitle falsely matched Pro');
}
items = [zhFastWithProSub, gemVersioned];
const pickedVer = findModelMenuOption('Pro');
if (!pickedVer || pickedVer.getAttribute('id') !== 'gem-ver') {
  throw new Error('versioned decimal sublabel 3.1 Pro failed to match');
}
console.log('USERSCRIPT_MODEL_MATCH_OK');
"""
        proc = subprocess.run(
            [node_bin, "-e", harness, str(js_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("USERSCRIPT_MODEL_MATCH_OK", proc.stdout)

    def test_strict_fail_closed_model_lock_blocks_send_on_downgrade(self):
        """10j-2. 严格 fail-closed 锁模型：无法切回目标模型时，手动发送、自动续接与无头派发均必须拦截发送。"""
        import shutil

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available in PATH")

        root_dir = Path(__file__).resolve().parent.parent
        js_path = root_dir / "scripts" / "gemini-mcp-auto-resume.user.js"
        worker_path = root_dir / "scripts" / "headless-resume-worker.mjs"
        worker_src = worker_path.read_text(encoding="utf-8")
        self.assertGreaterEqual(worker_src.count("reason: 'model_lock_blocked'"), 2)
        self.assertIn("if (!verifyRes || verifyRes.matched !== true)", worker_src)

        js_src = js_path.read_text(encoding="utf-8")
        self.assertGreaterEqual(js_src.count("const needsModelLock = modelLockEnabled && !isCurrentModelLocked();"), 2)
        self.assertGreaterEqual(js_src.count("if (isAutoMentionSending || isTriggering) {"), 2)
        self.assertIn("if (modelLockEnabled && blockedModelLockKey === lockBlockKey) return;", js_src)
        self.assertIn("const canSend = hasText || Boolean(findSendButton());", js_src)

        harness = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
function extractFn(name) {
  const idx = src.indexOf(`async function ${name}(`);
  if (idx < 0) throw new Error(`missing ${name}`);
  const bodyStart = src.indexOf(') {', idx);
  if (bodyStart < 0) throw new Error(`missing body for ${name}`);
  let depth = 0, started = false, end = idx;
  for (let i = bodyStart + 2; i < src.length; i++) {
    if (src[i] === '{') { depth++; started = true; }
    else if (src[i] === '}') { depth--; if (started && depth === 0) { end = i + 1; break; } }
  }
  return src.slice(idx, end);
}

let modelLockEnabled = true;
let isAutoMentionSending = false;
let isTriggering = false;
let sentCount = 0;
let clearedCount = 0;
let warnedReasons = [];
const CONFIG = { appMentionName: 'Web AI Local MCP', resumeSuffix: '继续' };
const document = { hidden: false };
const sleep = async () => {};
const findComposer = () => ({ tagName: 'DIV', focus() {}, dispatchEvent() { sentCount++; } });
const getComposerText = () => '';
const clearComposer = () => { clearedCount++; };
const moveCaretToEnd = () => {};
const insertTextIntoComposer = () => {};
const findMentionOption = () => null;
const findSendButton = () => ({ click() { sentCount++; } });
const updateAutoMentionBtn = () => {};
const reportCurrentSession = () => {};
const showModelLockBlockedWarning = (st) => { warnedReasons.push(st); };
const ensureLockedModel = async () => ({ ok: false, status: 'option_not_found' });
const currentResumeRoute = () => ('https://' + 'gemini.google.com/app/test');
const canLocallyAutoResume = () => true;

eval(extractFn('triggerAutoResume'));
eval(extractFn('autoAttachMentionAndSend'));

(async () => {
  await autoAttachMentionAndSend(findComposer(), { attachMention: false });
  if (sentCount !== 0) throw new Error('manual send was not blocked when model lock failed');
  if (warnedReasons.length !== 1 || warnedReasons[0] !== 'option_not_found') {
    throw new Error('missing warning on manual send block');
  }
  const resumeOut = await triggerAutoResume();
  if (!resumeOut || resumeOut.ok !== false || resumeOut.reason !== 'model_lock_blocked') {
    throw new Error('auto-resume was not blocked when model lock failed: ' + JSON.stringify(resumeOut));
  }
  if (sentCount !== 0 || clearedCount !== 0) {
    throw new Error('auto-resume mutated composer or sent despite model lock block');
  }
  console.log('STRICT_MODEL_LOCK_BLOCK_OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            [node_bin, "-e", harness, str(js_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("STRICT_MODEL_LOCK_BLOCK_OK", proc.stdout)

    def test_round14_prefix_posix_func_heredoc_and_server_heartbeat(self):
        """10k. Round 14 回归：前缀修饰 POSIX 函数定义、$(...) 内 function/f() case、空引号/单引号续行 here-doc、跨行空 case 及 server 错误响应心跳隔离。"""
        import asyncio
        import server
        from orchestrator.guard import (
            _analyze_test_command,
            _is_git_commit_command,
            extract_command_scope_targets,
        )

        proj_a = self.root / "r14_a"
        proj_b = self.root / "r14_b"
        proj_a.mkdir(parents=True, exist_ok=True)
        proj_b.mkdir(parents=True, exist_ok=True)

        # 1) 前缀修饰的 POSIX 函数定义 `{ f() { cd /b; }; }` 绝不能覆盖 proj_a 的提交门禁，也绝不能伪造 proj_b 的单测通过
        t_commit = extract_command_scope_targets(f"{{ f() {{ cd {proj_b}; }}; }} && git commit -m x", proj_a)
        self.assertIn(proj_a.resolve(), t_commit["commit_dirs"])

        t_test = extract_command_scope_targets(f"{{ f() {{ cd {proj_b}; }}; }} && pytest", proj_a)
        self.assertNotIn(proj_b.resolve(), t_test["test_dirs"])

        self.assertEqual(_analyze_test_command("{ f() { pytest; }; }"), (True, False))
        self.assertEqual(_analyze_test_command("{ f() (pytest); }"), (True, False))
        self.assertEqual(_analyze_test_command("{ f() { echo hi; }; } && pytest"), (True, True))

        # 2) $(...) 内 function f { case ... } 与 f() { case ... } 必须保持命令位，阻止 case ')' 提前闭合 $(...)
        self.assertTrue(
            _is_git_commit_command('echo "$(function f { case x in a) echo hi ;; esac; }; git commit -m bypass)"')
        )
        self.assertTrue(
            _is_git_commit_command('echo "$(f() { case x in a) echo hi ;; esac; }; git commit -m bypass)"')
        )
        self.assertTrue(
            _is_git_commit_command('echo "$(function f() { case x in a) echo hi ;; esac; }; git commit -m bypass)"')
        )

        # 3) $(...) 内空引号 here-doc 分隔符 <<'' / <<"" 与未加引号/单引号 \<换行> 分隔符
        self.assertTrue(_is_git_commit_command("echo \"$(cat <<''\n)\n\ngit commit -m x\n)\""))
        self.assertTrue(_is_git_commit_command('echo "$(cat <<""\n)\n\ngit commit -m x\n)"'))
        self.assertTrue(_is_git_commit_command('echo "$(cat <<E\\\nOF\n)\nEOF\ngit commit -m x)"'))
        self.assertFalse(_is_git_commit_command("echo \"$(cat <<'E\\\nF'\nEF\ngit commit -m x)\""))

        # 4) 跨行空分支 case x\nin esac 绝不泄漏 case_depth
        t_case_ml = extract_command_scope_targets(f"(cd {proj_b} && case x\nin esac)\ngit commit -m x", proj_a)
        self.assertEqual(t_case_ml["commit_dirs"], [proj_a.resolve()])
        self.assertEqual(_analyze_test_command("case x\nin esac && pytest"), (True, True))

        # 5) 剩余 MCP 工具在报错返回时不附带跨项目默认心跳
        sid = "default"
        gsid_a = server._scope_sid_for_path(sid, str(proj_a))
        orch_guard.reset_session(gsid_a)
        orch_guard.record_file_mutated(gsid_a, [proj_a / "dirty.py"])
        server._remember_gate_scope(sid, gsid_a)

        async def _check_err_no_hb():
            r_list = await server.list_files(path=str(self.root / "definitely_missing_r14_dir"))
            self.assertNotIn("[Gate:", r_list)
            r_wt = await server.worktree_manage(action="invalid_action_r14")
            self.assertNotIn("[Gate:", r_wt)
            r_sw = await server.swarm(action="invalid_action_r14")
            self.assertNotIn("[Gate:", r_sw)
            r_mem = await server.read_project_memory(memory_id="definitely_missing_r14_mem", project_path=str(proj_b))
            self.assertNotIn("[Gate:", r_mem)

        try:
            asyncio.run(_check_err_no_hb())
        finally:
            orch_guard.reset_session(gsid_a)

    def test_round15_prefixed_shell_c_options_and_handoff_scope(self):
        """10l. Round 15 回归：前缀修饰 sh -c、shell -o/+o/+e 选项穿透，以及 read_handoff(recent) 跨项目心跳作用域隔离。"""
        import asyncio
        import server
        from orchestrator.guard import _is_git_commit_command, extract_command_scope_targets

        # 1) 控制前缀 + sh -c / bash -c 绝不绕过 git commit 门禁
        self.assertTrue(_is_git_commit_command('{ sh -c "git commit -m bypass"; }'))
        self.assertTrue(_is_git_commit_command('if true; then sh -c "git commit -m bypass"; fi'))
        self.assertTrue(_is_git_commit_command('! sh -c "git commit -m bypass"'))
        self.assertTrue(_is_git_commit_command('function f { sh -c "git commit -m bypass"; }; f'))

        # 2) -o <opt> / -eo <opt> / +e / +o <opt> 选项后接 -c 绝不漏检
        self.assertTrue(_is_git_commit_command('bash -o pipefail -c "git commit -m bypass"'))
        self.assertTrue(_is_git_commit_command('bash -eo pipefail -c "git commit -m bypass"'))
        self.assertTrue(_is_git_commit_command('sh -o errexit -c "git commit -m bypass"'))
        self.assertTrue(_is_git_commit_command('bash +e -c "git commit -m bypass"'))
        self.assertTrue(_is_git_commit_command('zsh +o err_exit -c "git commit -m bypass"'))

        proj_a = self.root / "r15_a"
        proj_b = self.root / "r15_b"
        proj_a.mkdir(parents=True, exist_ok=True)
        proj_b.mkdir(parents=True, exist_ok=True)
        t_opt = extract_command_scope_targets(f'bash -o pipefail -c "cd {proj_b} && git commit -m x"', proj_a)
        self.assertIn(proj_b.resolve(), t_opt["commit_dirs"])

        # 3) read_handoff(action='recent', project_path=proj_b) 不得泄漏 proj_a 心跳
        sid = "default"
        gsid_a = server._scope_sid_for_path(sid, str(proj_a))
        gsid_b = server._scope_sid_for_path(sid, str(proj_b))
        orch_guard.reset_session(gsid_a)
        orch_guard.reset_session(gsid_b)
        orch_guard.record_file_mutated(gsid_a, [proj_a / "dirty.py"])
        server._remember_gate_scope(sid, gsid_a)
        try:
            r_recent = asyncio.run(server.read_handoff(action="recent", project_path=str(proj_b)))
            self.assertNotIn("已改 1 代码文件", r_recent)
        finally:
            orch_guard.reset_session(gsid_a)
            orch_guard.reset_session(gsid_b)

    def test_round16_shell_c_trailing_options_and_handoff_bg_scope(self):
        """10m. Round 16 回归：-c 后续选项/--/-O/--rcfile/--init-file 穿透，以及 session_handoff(load/list) 与 get_background_job 跨项目心跳作用域隔离。"""
        import asyncio
        import time
        import server
        from orchestrator.guard import _is_git_commit_command, extract_command_scope_targets

        # 1) -c 后带选项/--/-O/--rcfile/--init-file 均须识别内层 git commit
        for cmd in (
            'sh -c -e "git commit -m bypass"',
            'bash -c -- "git commit -m bypass"',
            'bash -c - "git commit -m bypass"',
            'bash -c -o pipefail "git commit -m bypass"',
            'bash -co pipefail "git commit -m bypass"',
            'bash -oc pipefail "git commit -m bypass"',
            'bash -O extglob -c "git commit -m bypass"',
            'bash +O extglob -c "git commit -m bypass"',
            'bash --rcfile /dev/null -c "git commit -m bypass"',
            'bash --init-file /dev/null -c "git commit -m bypass"',
            'zsh -opipefail -c "git commit -m bypass"',
            'zsh +opipefail -c "git commit -m bypass"',
            'zsh -c -opipefail "git commit -m bypass"',
            'zsh -copipefail "git commit -m bypass"',
            'zsh -co pipefail "git commit -m bypass"',
            'ksh -oerrexit -c "git commit -m bypass"',
        ):
            self.assertTrue(_is_git_commit_command(cmd), f"failed to catch: {cmd}")
        self.assertFalse(_is_git_commit_command('bash script.sh -c "git commit -m not_executed"'))
        self.assertFalse(_is_git_commit_command('zsh -onorcs "git commit -m not_executed"'))

        proj_a = self.root / "r16_a"
        proj_b = self.root / "r16_b"
        proj_a.mkdir(parents=True, exist_ok=True)
        proj_b.mkdir(parents=True, exist_ok=True)
        t_c = extract_command_scope_targets(f'bash -co pipefail "cd {proj_b} && git commit -m x"', proj_a)
        self.assertIn(proj_b.resolve(), t_c["commit_dirs"])

        # 2) read_handoff(load/list, project_path=proj_b) 与 get_background_job(job_b) 不得泄漏 proj_a 心跳
        sid = "default"
        gsid_a = server._scope_sid_for_path(sid, str(proj_a))
        gsid_b = server._scope_sid_for_path(sid, str(proj_b))
        orch_guard.reset_session(gsid_a)
        orch_guard.reset_session(gsid_b)
        orch_guard.record_file_mutated(gsid_a, [proj_a / "dirty.py"])
        server._remember_gate_scope(sid, gsid_a)

        log_b = proj_b / "job_b.log"
        log_b.write_text("ok\n", encoding="utf-8")
        jid = "bg-r16-scope-test"
        now_t = time.time()
        server._BG_JOBS[jid] = {
            "job_id": jid,
            "session_id": sid,
            "gate_session_id": gsid_b,
            "command": "echo ok",
            "cwd": str(proj_b),
            "pid": os.getpid(),
            "proc": None,
            "log_path": str(log_b),
            "interactive": False,
            "started_at": now_t - 1,
            "started_mono": time.monotonic() - 1,
            "last_output_size": 3,
            "last_output_mono": time.monotonic(),
            "last_stall_warn_mono": 0.0,
            "notified_finished": False,
            "finished_at": now_t,
            "finished_mono": time.monotonic(),
            "returncode": 0,
            "done_event": asyncio.Event(),
            "profile": "default",
            "profile_label": "常规后台任务",
            "stall_seconds": 180,
            "recommended_wait": 15,
        }
        try:
            r_list = asyncio.run(server.read_handoff(action="list", project_path=str(proj_b)))
            self.assertNotIn("已改 1 代码文件", r_list)
            with mock.patch.object(
                server,
                "load_session_handoff",
                return_value=({"project": "r16_b", "project_path": str(proj_b)}, "# handoff b"),
            ):
                r_load_by_entry = asyncio.run(server.read_handoff(action="load", project="r16_b"))
            self.assertNotIn("已改 1 代码文件", r_load_by_entry)
            r_bg = asyncio.run(server.get_background_job(job_id=jid, wait_seconds=0))
            self.assertNotIn("已改 1 代码文件", r_bg)
        finally:
            server._BG_JOBS.pop(jid, None)
            orch_guard.reset_session(gsid_a)
            orch_guard.reset_session(gsid_b)

    def test_open_source_privacy_clean(self):
        """开源卫生校验：公开代码与文档中不硬编码个人绝对用户路径。"""
        import re as _re

        personal_path_re = _re.compile(r"/Users/[A-Za-z0-9._-]+/")
        targets = [
            REPO_ROOT / "server.py",
            REPO_ROOT / "hooks_engine.py",
            REPO_ROOT / ".env.example",
            REPO_ROOT / "README.md",
            REPO_ROOT / "README.zh-CN.md",
            REPO_ROOT / "CHANGELOG.md",
            REPO_ROOT / "scripts" / "headless-resume-worker.mjs",
            REPO_ROOT / "orchestrator" / "__init__.py",
            REPO_ROOT / "orchestrator" / "guard.py",
            REPO_ROOT / "orchestrator" / "redteam.py",
            REPO_ROOT / "orchestrator" / "sibling_radar.py",
            REPO_ROOT / "mcp_server" / "__init__.py",
            REPO_ROOT / "mcp_server" / "file_utils.py",
            REPO_ROOT / "mcp_server" / "doctor.py",
            REPO_ROOT / "mcp_server" / "work_gate_tool.py",
        ]
        for path in targets:
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(personal_path_re.search(text), f"Personal /Users/ path found in {path}")

    def test_userscript_auto_approve_permission_dialog_and_shadow_dom(self):
        """10j-3. 油猴脚本自动点击 Gemini MCP 权限弹窗：兼容新文案变体、Shadow DOM 与含工具参数的卡片，拦截危险对话。"""
        import shutil

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")

        js_path = REPO_ROOT / "scripts" / "gemini-mcp-auto-resume.user.js"
        harness = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const extractBlock = (anchor, endAnchor) => {
  const s = src.indexOf(anchor);
  const e = src.indexOf(endAnchor, s);
  if (s < 0 || e < 0) throw new Error('missing block: ' + anchor);
  return src.slice(s, e);
};
const ownershipBlock = extractBlock('  let bridgeOwnership =', '  function isVisible(el)');
const block = extractBlock('  const APPROVE_ALWAYS_LABELS =', '  function createStatusPill()');

let bodyEl = null;
let autoApproveEnabled = true;
let lastAutoApproveAt = 0;
let autoApproveCount = 0;
let approveCooldownTimer = null;
let autoApproveFeedbackTimer = null;
const clickedApproveButtons = new WeakMap();
const CONFIG = { autoApproveCooldownMs: 0, autoApproveButtonRetryMs: 4000 };
const location = { origin: 'https://gemini.google.com', pathname: '/app/abc123', href: 'https://gemini.google.com/app/abc123' };
const window = {};
const document = {
  get body() { return bodyEl; },
  get documentElement() { return bodyEl; },
  getElementById: () => null,
};
const isVisible = (el) => Boolean(el && el.nodeType === 1 && !el.hidden);
const updateAutoApproveBtn = () => {};
const scheduleApproveCheck = () => {};
let nextBridgeReply = { ok: true, watcher_enabled: true, session: { delegate_managed: false, resume_pending: false, delegate_retired: false } };
const localBridgePost = async () => nextBridgeReply;
const detectCurrentGoogleEmail = () => '';
let modelLockEnabled = true;
let modelLockTarget = 'Pro 高';
const PointerEvent = function(type, opts) { return { type, ...opts }; };
const MouseEvent = function(type, opts) { return { type, ...opts }; };

function mkNode(tag, opts = {}, children = []) {
  const node = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    className: opts.className || '',
    disabled: Boolean(opts.disabled),
    hidden: Boolean(opts.hidden),
    attrs: opts.attrs || {},
    children: [],
    childNodes: [],
    parentElement: null,
    parentNode: null,
    shadowRoot: null,
    events: [],
    clicked: 0,
    get innerText() {
      const own = opts.text || '';
      const childText = this.children.map((c) => c.innerText).join(' ');
      const shadowText = this.shadowRoot ? this.shadowRoot.children.map((c) => c.innerText).join(' ') : '';
      return [own, childText, shadowText].filter(Boolean).join(' ');
    },
    get textContent() { return this.innerText; },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    matches(sel) {
      return sel.split(',').some((s) => {
        s = s.trim().replace(/\s+i$/, '');
        if (s === 'dialog') return this.tagName === 'DIALOG';
        if (s === 'mat-dialog-container') return this.tagName === 'MAT-DIALOG-CONTAINER';
        if (s === '[role="dialog"]') return this.attrs.role === 'dialog';
        if (s.includes('permission')) return this.className.toLowerCase().includes('permission');
        if (s.includes('confirmation')) return this.className.toLowerCase().includes('confirmation');
        return false;
      });
    },
    closest() { return null; },
    focus() {},
    dispatchEvent(ev) { this.events.push(ev.type); return true; },
    click() { this.clicked += 1; },
  };
  for (const ch of children) {
    ch.parentElement = node;
    ch.parentNode = node;
    node.children.push(ch);
    node.childNodes.push(ch);
  }
  if (opts.text) {
    node.childNodes.push({ nodeType: 3, nodeValue: opts.text });
  }
  return node;
}

eval(ownershipBlock + '\n' + block + '\n' + `
(async () => {
  // 0. 归属护栏回归：冷启动(unknown)、无头守护普通会话(managed)、带陈旧 resume_pending 的普通会话均不得拦截手动自动@与自动允许，仅委派会话(delegateKnown)拦截
  if (!canManualPageAutomation()) throw new Error('cold-start unknown route must allow manual automation');
  await reportCurrentSession();
  if (canLocallyAutoResume()) throw new Error('managed watcher route must keep local auto-resume disabled');
  if (!canManualPageAutomation()) throw new Error('ordinary watcher-managed route must allow auto-approve & auto-mention');
  nextBridgeReply = { ok: true, watcher_enabled: true, session: { delegate_managed: false, resume_pending: true, delegate_retired: false } };
  await reportCurrentSession();
  if (!canManualPageAutomation()) throw new Error('ordinary route with stale resume_pending must still allow manual automation');
  nextBridgeReply = { ok: true, watcher_enabled: true, session: { delegate_managed: true, resume_pending: false, delegate_retired: false } };
  await reportCurrentSession();
  if (canManualPageAutomation()) throw new Error('delegate-owned route must block manual automation');
  // 切换至新的普通对话路由（watcher_enabled=true 且含陈旧 resume_pending），验证后续自动允许与安全拦截
  location.pathname = '/app/ordinary999';
  location.href = 'https://gemini.google.com/app/ordinary999';
  nextBridgeReply = { ok: true, watcher_enabled: true, session: { delegate_managed: false, resume_pending: true, delegate_retired: false } };
  await reportCurrentSession();
  if (!canManualPageAutomation()) throw new Error('ordinary switched route must allow auto-approve');

  // 1. 变体文案 & 拒绝兄弟文案校验
  if (classifyApproveLabel('始终允许此工具') !== 1) throw new Error('expected variant always allow=1');
  if (classifyApproveLabel('Allow for this chat') !== 2) throw new Error('expected Allow for this chat=2');
  if (classifyApproveLabel('允许使用') !== 3) throw new Error('expected 允许使用=3');
  if (classifyApproveLabel('不允许') !== 0) throw new Error('negative label must return 0');
  if (!isRejectSiblingLabel('暂不允许') || !isRejectSiblingLabel('Skip')) throw new Error('reject sibling variant missed');

  // 2. Shadow DOM + <dialog> + 强 MCP 参数含「麦克风」不应误拦，且应派发 pointer/mouse/click
  const rejectBtn = mkNode('button', { text: '拒绝' });
  const allowBtn = mkNode('button', { text: '允许使用' });
  const shadowHost = mkNode('mcp-confirm-card', {});
  const cardInner = mkNode('div', { text: 'Web AI Local MCP 工具调用 search_files 关键词「麦克风权限」需要您的许可' }, [rejectBtn, allowBtn]);
  shadowHost.shadowRoot = {
    nodeType: 11,
    host: shadowHost,
    children: [cardInner],
    get innerText() { return cardInner.innerText; },
    get textContent() { return cardInner.innerText; },
  };
  cardInner.parentNode = shadowHost.shadowRoot;
  const dialog = mkNode('dialog', { text: '确认操作' }, [shadowHost]);
  bodyEl = mkNode('body', {}, [dialog]);

  if (!tryAutoApprovePermission()) throw new Error('expected Shadow DOM MCP dialog to auto-approve');
  if (allowBtn.clicked !== 1 || rejectBtn.clicked !== 0) throw new Error('expected allowBtn clicked once');
  if (!allowBtn.events.includes('pointerdown') || !allowBtn.events.includes('mousedown')) {
    throw new Error('expected pointer and mouse events dispatched on button');
  }

  // 3. 浏览器纯麦克风权限弹窗（无 MCP 语境）与删除对话弹窗绝不能自动点击
  const micAllow = mkNode('button', { text: '始终允许' });
  const micDeny = mkNode('button', { text: '拒绝' });
  const micDialog = mkNode('dialog', { text: 'gemini.google.com 请求使用您的麦克风权限' }, [micAllow, micDeny]);
  bodyEl = mkNode('body', {}, [micDialog]);
  lastAutoApproveAt = 0;
  if (tryAutoApprovePermission()) throw new Error('browser microphone prompt must NOT auto-approve');

  const delAllow = mkNode('button', { text: '始终允许' });
  const delDeny = mkNode('button', { text: '取消' });
  const delDialog = mkNode('dialog', { text: '确定要删除此对话吗？MCP 记录将被移除' }, [delAllow, delDeny]);
  bodyEl = mkNode('body', {}, [delDialog]);
  lastAutoApproveAt = 0;
  if (tryAutoApprovePermission()) throw new Error('delete chat prompt must NOT auto-approve');

  console.log('USERSCRIPT_AUTO_APPROVE_OK');
})().catch((err) => { console.error(err); process.exit(1); });
`);
"""
        proc = subprocess.run(
            [node_bin, "-e", harness, str(js_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("USERSCRIPT_AUTO_APPROVE_OK", proc.stdout)

    def test_dialogue_foreground_lease_and_headless_mutual_exclusion(self):
        """10j-4. 普通对话前台短租约与无头巡检互斥：可见暂停巡检、在途租约防撕毁、无头运行中拒绝租约、委派会话独占且路由不泄漏隐私。"""
        import json
        from starlette.requests import Request
        import headless_resume

        orig_sessions = dict(headless_resume._WATCHED_SESSIONS)
        orig_enabled = headless_resume._ENABLED
        orig_retired = dict(headless_resume._RETIRED_DELEGATE_DIGESTS)
        try:
            headless_resume._WATCHED_SESSIONS.clear()
            headless_resume._RETIRED_DELEGATE_DIGESTS.clear()
            headless_resume._ENABLED = True

            origin = "https://" + "gemini.google.com"
            url = f"{origin}/app/dialogue_lease_01"
            with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                sess = headless_resume.register_watched_session(
                    url, title="普通对话测试", foreground_visible=True
                )
            self.assertGreater(sess.get("foreground_visible_until", 0.0), time.time())

            # 前台可见时，后台巡检跳过该普通对话
            with headless_resume._LOCK:
                cand = headless_resume._next_watcher_candidate_locked(time.time(), set(), 3, False)
            self.assertIsNone(cand)
            poll_res = headless_resume.trigger_headless_resume(url, source="poll")
            self.assertFalse(poll_res.get("ok"))
            self.assertEqual(poll_res.get("reason"), "foreground_active")

            # 申请前台短租约成功，并发二次申请被拒
            with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                lease1 = headless_resume.acquire_foreground_resume_lease(url, lease_seconds=60)
            self.assertTrue(lease1.get("ok"))
            self.assertEqual(lease1.get("reason"), "granted")
            lid = lease1["lease_id"]
            self.assertTrue(lease1["session"]["foreground_leased"])
            self.assertEqual(lease1["session"]["headless_phase"], "idle")

            lease2 = headless_resume.acquire_foreground_resume_lease(url, lease_seconds=60)
            self.assertFalse(lease2.get("ok"))
            self.assertEqual(lease2.get("reason"), "foreground_leased")

            # 持有在途租约期间收到切后台心跳，不可撕毁正在进行的租约
            with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                headless_resume.register_watched_session(url, foreground_visible=False)
            self.assertEqual(headless_resume._WATCHED_SESSIONS[url].get("foreground_lease_id"), lid)

            # 正常取消释放租约后，后台无头巡检可立即接管
            rel_cancel = headless_resume.release_foreground_resume_lease(url, lease_id=lid, sent=False)
            self.assertTrue(rel_cancel.get("released"))
            self.assertFalse(rel_cancel["session"]["foreground_leased"])
            with headless_resume._LOCK:
                cand2 = headless_resume._next_watcher_candidate_locked(time.time(), set(), 3, False)
            self.assertIsNotNone(cand2)
            self.assertEqual(cand2[0], url)

            # 发送后释放保留宽限窗，切后台常规心跳不得抹除宽限窗或击穿错误/空闲退避
            with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                lease3 = headless_resume.acquire_foreground_resume_lease(url, lease_seconds=60)
            self.assertTrue(lease3.get("ok"))
            # 空/错误 lease_id 不得劫持或释放当前租约
            self.assertFalse(headless_resume.release_foreground_resume_lease(url, lease_id="", sent=False).get("released"))
            self.assertFalse(headless_resume.release_foreground_resume_lease(url, lease_id="wrongid000", sent=False).get("released"))
            # 持有前台租约期间，即便另一标签页显式 source="trigger" 也不可撕毁租约并发双发
            trig_blocked = headless_resume.trigger_headless_resume(url, source="trigger")
            self.assertFalse(trig_blocked.get("ok"))
            self.assertEqual(trig_blocked.get("reason"), "foreground_leased")
            self.assertEqual(headless_resume._WATCHED_SESSIONS[url].get("foreground_lease_id"), lease3["lease_id"])

            rel_sent = headless_resume.release_foreground_resume_lease(url, lease_id=lease3["lease_id"], sent=True)
            self.assertTrue(rel_sent.get("released"))
            self.assertTrue(rel_sent["session"]["foreground_leased"])
            # 进入 25s 宽限期后，延迟到达的旧 release(sent=False) 与切后台心跳均不得清零宽限期
            self.assertFalse(
                headless_resume.release_foreground_resume_lease(url, lease_id=lease3["lease_id"], sent=False).get("released")
            )
            with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                headless_resume.register_watched_session(url, foreground_visible=False)
            self.assertGreater(headless_resume._WATCHED_SESSIONS[url].get("foreground_lease_until", 0.0), time.time())
            poll_grace = headless_resume.trigger_headless_resume(url, source="poll")
            self.assertEqual(poll_grace.get("reason"), "foreground_leased")
            trig_grace = headless_resume.trigger_headless_resume(url, source="trigger")
            self.assertEqual(trig_grace.get("reason"), "foreground_leased")

            # 错误/空闲退避期间，后台重复及可见切后台 foreground_visible=False 心跳均不得重置 next_poll_at
            s_ref = headless_resume._WATCHED_SESSIONS[url]
            s_ref["foreground_lease_id"] = ""
            s_ref["foreground_lease_until"] = 0.0
            s_ref["foreground_visible_until"] = 0.0
            s_ref["last_foreground_resume_at"] = 0.0
            backoff_ts = time.time() + 180.0
            s_ref["next_poll_at"] = backoff_ts
            s_ref["last_status"] = "draft_present"
            with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                headless_resume.register_watched_session(url, foreground_visible=False)
            self.assertGreaterEqual(s_ref.get("next_poll_at", 0.0), backoff_ts)

            for err_status, err_msg in (
                ("auth_required", "需要登录"),
                ("failed", "页面异常"),
                ("approved_permission", ""),
            ):
                s_ref["foreground_visible_until"] = time.time() + 75.0
                s_ref["next_poll_at"] = backoff_ts
                s_ref["last_status"] = err_status
                s_ref["last_error"] = err_msg
                with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                    headless_resume.register_watched_session(url, foreground_visible=False)
                self.assertGreaterEqual(
                    s_ref.get("next_poll_at", 0.0), backoff_ts, f"{err_status} backoff must not reset on tab hide"
                )
            s_ref["last_error"] = ""

            # 只读巡检偶遇用户自发生成（headless_turn_active=False）不得上报 headless_phase=running 或绕过前台归属
            s_ref["foreground_visible_until"] = time.time() + 75.0
            s_ref["next_poll_at"] = 0.0
            s_ref["last_status"] = "generating"
            s_ref["headless_turn_active"] = False
            s_ref["last_checked_at"] = int(time.time())
            self.assertEqual(headless_resume.summarize_session_for_bridge(s_ref)["headless_phase"], "idle")
            with headless_resume._LOCK:
                self.assertIsNone(headless_resume._next_watcher_candidate_locked(time.time(), set(), 3, False))

            # 无头续接途中自动允许权限弹窗（approved_permission + headless_turn_active=True）保持 running 且不放行前台租约
            s_ref["headless_turn_active"] = True
            s_ref["last_status"] = "approved_permission"
            s_ref["last_checked_at"] = int(time.time())
            self.assertEqual(headless_resume.summarize_session_for_bridge(s_ref)["headless_phase"], "running")
            perm_blocked = headless_resume.acquire_foreground_resume_lease(url, lease_seconds=60)
            self.assertFalse(perm_blocked.get("ok"))
            self.assertEqual(perm_blocked.get("reason"), "headless_in_progress")
            with headless_resume._LOCK:
                cand_perm = headless_resume._next_watcher_candidate_locked(time.time(), set(), 3, False)
            self.assertIsNotNone(cand_perm)
            # 用户主动发消息（reset_backoff=True，无在途 RPC）可清理 approved_permission 状态
            with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                headless_resume.register_watched_session(url, reset_backoff=True)
            self.assertEqual(s_ref.get("last_status"), "watching")
            self.assertFalse(s_ref.get("headless_turn_active"))

            # 无头真正发起续接并处于生成中（headless_turn_active=True），拒绝租约且不覆写 lock_model/account_id，同时后台巡检继续跟踪
            s_ref["headless_turn_active"] = True
            s_ref["last_status"] = "generating"
            s_ref["account_id"] = "acct-orig"
            s_ref["lock_model"] = "Pro 高"
            s_ref["resume_rpc_id"] = "rpc1234567"
            s_ref["resume_pending"] = {"id": "rpc1234567", "kind": "unknown", "created_at": int(time.time())}
            with mock.patch.object(headless_resume, "_resume_rpc_pending", return_value=True):
                lease_blocked = headless_resume.acquire_foreground_resume_lease(
                    url, account_id="acct-other", lock_model="", lease_seconds=60
                )
                # 在途 RPC 期间即使收到 reset_backoff=True 也不得撕掉 resume_pending
                headless_resume.register_watched_session(url, reset_backoff=True)
            self.assertFalse(lease_blocked.get("ok"))
            self.assertEqual(lease_blocked.get("reason"), "headless_in_progress")
            self.assertEqual(lease_blocked["session"]["headless_phase"], "running")
            self.assertEqual(s_ref.get("account_id"), "acct-orig")
            self.assertEqual(s_ref.get("lock_model"), "Pro 高")
            self.assertTrue(s_ref.get("resume_pending"))

            # 预留窗口期（_resume_rpc_pending 尚为 False，但 last_status='resuming' 未过期）也不得被 reset_backoff=True 撕掉票据
            s_ref["last_status"] = "resuming"
            s_ref["resuming_started_at"] = time.time()
            with mock.patch.object(headless_resume, "_resume_rpc_pending", return_value=False):
                headless_resume.register_watched_session(url, reset_backoff=True)
            self.assertTrue(s_ref.get("resume_pending"))

            # 同源回归：已跨 180s TTL 的 unknown 票据在在途 RPC 或预留窗口内，trigger_headless_resume 与 acquire_foreground_resume_lease 均不得提前 pop
            expired_ticket = {"id": "rpc1234567", "kind": "unknown", "created_at": int(time.time()) - 300}
            s_ref["resume_pending"] = dict(expired_ticket)
            s_ref["last_status"] = "resuming"
            s_ref["resuming_started_at"] = time.time()
            with mock.patch.object(headless_resume, "_resume_rpc_pending", return_value=True), mock.patch.object(
                headless_resume, "_save_watcher_config_locked", return_value=True
            ):
                trig_in_flight = headless_resume.trigger_headless_resume(url, source="trigger")
            self.assertFalse(trig_in_flight.get("ok"))
            self.assertEqual(trig_in_flight.get("reason"), "in_progress")
            self.assertEqual(s_ref.get("resume_pending"), expired_ticket)

            with mock.patch.object(headless_resume, "_resume_rpc_pending", return_value=False), mock.patch.object(
                headless_resume, "_save_watcher_config_locked", return_value=True
            ):
                acq_reserved = headless_resume.acquire_foreground_resume_lease(url, lease_seconds=60)
                trig_reserved = headless_resume.trigger_headless_resume(url, source="trigger")
            self.assertFalse(acq_reserved.get("ok"))
            self.assertEqual(acq_reserved.get("reason"), "headless_in_progress")
            self.assertFalse(trig_reserved.get("ok"))
            self.assertEqual(trig_reserved.get("reason"), "in_progress")
            self.assertEqual(s_ref.get("resume_pending"), expired_ticket)

            s_ref["last_status"] = "generating"
            s_ref["resuming_started_at"] = 0.0
            s_ref.pop("resume_rpc_id", None)
            s_ref.pop("resume_pending", None)
            with headless_resume._LOCK:
                cand_track = headless_resume._next_watcher_candidate_locked(time.time(), set(), 3, False)
            self.assertIsNotNone(cand_track)
            self.assertEqual(cand_track[0], url)

            # 委派会话拒绝前台租约
            d_url = f"{origin}/app/delegate_lease_02"
            headless_resume._WATCHED_SESSIONS[d_url] = {
                "url": d_url,
                "title": "委派会话",
                "account_id": "acct-1",
                "last_seen": int(time.time()),
                "last_status": "watching",
                "delegate_task_id": "dt-lease-test",
            }
            with mock.patch.object(headless_resume, "_is_delegate_task_active", return_value=True):
                d_lease = headless_resume.acquire_foreground_resume_lease(d_url, lease_seconds=60)
            self.assertFalse(d_lease.get("ok"))
            self.assertEqual(d_lease.get("reason"), "delegate_managed")

            # 验证 server 路由 /activity/watcher/register 与 /activity/watcher/lease 仅返回脱敏摘要
            def _mk_req(path: str, body: dict) -> Request:
                raw = json.dumps(body).encode("utf-8")
                scope = {
                    "type": "http",
                    "asgi": {"version": "3.0"},
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode("ascii"),
                    "query_string": b"",
                    "headers": [
                        (b"host", b"127.0.0.1:8765"),
                        (b"content-type", b"application/json"),
                        (b"origin", origin.encode("utf-8")),
                    ],
                    "client": ("127.0.0.1", 54321),
                    "server": ("127.0.0.1", 8765),
                    "path_params": {},
                }
                async def _recv():
                    return {"type": "http.request", "body": raw, "more_body": False}
                return Request(scope, _recv)

            s_ref["last_status"] = "watching"
            s_ref["last_error"] = "secret-local-error"
            s_ref["account_id"] = "acct-secret"
            with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                reg_resp = _run(
                    server.activity_watcher_register(
                        _mk_req("/activity/watcher/register", {"url": url, "foreground_visible": True})
                    )
                )
            self.assertEqual(reg_resp.status_code, 200)
            reg_data = json.loads(reg_resp.body.decode("utf-8"))
            self.assertTrue(reg_data["ok"])
            self.assertEqual(reg_data["session"]["headless_phase"], "idle")
            self.assertNotIn("account_id", reg_data["session"])
            self.assertNotIn("last_error", reg_data["session"])
            self.assertNotIn("title", reg_data["session"])
            s_ref["last_error"] = ""

            with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                acq_resp = _run(
                    server.activity_watcher_lease(
                        _mk_req("/activity/watcher/lease", {"url": url, "action": "acquire", "lease_seconds": 60})
                    )
                )
            self.assertEqual(acq_resp.status_code, 200)
            acq_data = json.loads(acq_resp.body.decode("utf-8"))
            self.assertTrue(acq_data["ok"])
            self.assertTrue(acq_data["session"]["foreground_leased"])
            rel_resp = _run(
                server.activity_watcher_lease(
                    _mk_req(
                        "/activity/watcher/lease",
                        {"url": url, "action": "release", "lease_id": acq_data["lease_id"], "sent": False},
                    )
                )
            )
            self.assertEqual(rel_resp.status_code, 200)
            rel_data = json.loads(rel_resp.body.decode("utf-8"))
            self.assertTrue(rel_data["released"])

            # 手动暂停 MCP 续接时，服务端同步记录 auto_resume_paused=True，切后台/巡检/显式触发均不得偷发
            with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                pause_resp = _run(server.activity_watcher_register(
                    _mk_req("/activity/watcher/register", {"url": url, "foreground_visible": False, "auto_resume_enabled": False})
                ))
            self.assertEqual(pause_resp.status_code, 200)
            self.assertTrue(json.loads(pause_resp.body.decode("utf-8"))["session"]["auto_resume_paused"])
            # 即使处于 headless_turn_active=True 窗口内且无未决 resume_pending，也绝不可绕过 auto_resume_paused 偷发新一轮
            s_ref["headless_turn_active"] = True
            s_ref["last_status"] = "generating"
            s_ref["last_checked_at"] = int(time.time())
            s_ref["next_poll_at"] = 0.0
            s_ref["foreground_visible_until"] = time.time() + 60.0
            saved_title = s_ref.get("title")
            with headless_resume._LOCK:
                self.assertIsNone(headless_resume._next_watcher_candidate_locked(time.time(), set(), 3, False))
            s_ref["next_poll_at"] = time.time() + 120.0
            self.assertEqual(headless_resume.trigger_headless_resume(url, source="poll").get("reason"), "paused_by_user")
            self.assertEqual(
                headless_resume.trigger_headless_resume(url, title="不应覆盖", source="trigger").get("reason"),
                "paused_by_user",
            )
            # 被拒路径不得提前改写会话字段
            self.assertEqual(s_ref.get("title"), saved_title)
            self.assertGreater(s_ref.get("foreground_visible_until", 0.0), time.time())
            self.assertGreater(s_ref.get("next_poll_at", 0.0), time.time())
            # 暂停状态下释放租约（sent=False）也不得把 next_poll_at 清零（清空前文残留 last_error 以真实命中 auto_resume_paused 门禁）
            s_ref["last_error"] = ""
            s_ref["foreground_lease_id"] = "pausedlease1"
            s_ref["foreground_lease_until"] = time.time() + 30.0
            rel_paused = headless_resume.release_foreground_resume_lease(url, lease_id="pausedlease1", sent=False)
            self.assertTrue(rel_paused.get("released"))
            self.assertGreater(s_ref.get("next_poll_at", 0.0), time.time())
            s_ref["headless_turn_active"] = False
            s_ref["last_status"] = "watching"
            s_ref["foreground_visible_until"] = 0.0

            # 手动恢复开启后，解除 auto_resume_paused 且允许后台重新纳入巡检候选
            s_ref["next_poll_at"] = 0.0
            with mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                resume_resp = _run(server.activity_watcher_register(
                    _mk_req("/activity/watcher/register", {"url": url, "foreground_visible": False, "auto_resume_enabled": True})
                ))
            self.assertEqual(resume_resp.status_code, 200)
            self.assertFalse(json.loads(resume_resp.body.decode("utf-8"))["session"]["auto_resume_paused"])
            with headless_resume._LOCK:
                cand_after = headless_resume._next_watcher_candidate_locked(time.time(), set(), 3, False)
            self.assertIsNotNone(cand_after)
            self.assertEqual(cand_after[0], url)

            # 排队等待写入 worker 期间用户点暂停，may_send_locked（guard_resume）必须拦截并返回 paused_by_user
            def _pause_mid_queue(_payload, _timeout, proc=None, guard_account="", late_resume_reply=None, guard_resume=None):
                s_ref["auto_resume_paused"] = True
                if guard_resume and not guard_resume():
                    raise headless_resume._ResumeBindingChanged("paused while queued")
                raise AssertionError("guard_resume should have blocked send after user paused")

            with mock.patch.object(headless_resume, "_ensure_worker_locked", return_value=object()), \
                 mock.patch.object(headless_resume, "_worker_rpc", side_effect=_pause_mid_queue), \
                 mock.patch.object(headless_resume, "_save_watcher_config_locked", return_value=True):
                queued_res = headless_resume.trigger_headless_resume(url, source="poll")
            self.assertFalse(queued_res.get("ok"))
            self.assertEqual(queued_res.get("reason"), "paused_by_user")
            self.assertFalse(s_ref.get("resume_pending"))
        finally:
            headless_resume._WATCHED_SESSIONS.clear()
            headless_resume._WATCHED_SESSIONS.update(orig_sessions)
            headless_resume._RETIRED_DELEGATE_DIGESTS.clear()
            headless_resume._RETIRED_DELEGATE_DIGESTS.update(orig_retired)
            headless_resume._ENABLED = orig_enabled

    def test_userscript_dialogue_foreground_lease_and_pill_lock_state_machine(self):
        """10j-5. 油猴 1.7.11 状态机：前台短租约直发权限、草稿暂停防偷发、无头处理中持久锁定防闪烁、完成后高亮提示刷新与瞬态回退。"""
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")

        js_path = REPO_ROOT / "scripts" / "gemini-mcp-auto-resume.user.js"
        harness = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const extractBlock = (anchor, endAnchor) => {
  const s = src.indexOf(anchor);
  const e = src.indexOf(endAnchor, s);
  if (s < 0 || e < 0) throw new Error('missing block: ' + anchor);
  return src.slice(s, e);
};
const ownershipBlock = extractBlock('  let bridgeOwnership =', '  function isVisible(el)');
const updatePillBlock = extractBlock('  function updatePill(', '  async function pollLoop()');

let enabled = true;
let autoApproveEnabled = false;
let consecutiveCount = 0;
let modelLockEnabled = true;
let modelLockTarget = 'Pro 高';
const CONFIG = { maxConsecutive: 30 };
const ORIGIN = 'https://' + 'gemini.google.com';
const location = {
  origin: ORIGIN,
  pathname: '/app/chat_dialogue_01',
  href: ORIGIN + '/app/chat_dialogue_01',
};
const pillEl = { textContent: '', title: '', style: { opacity: '', borderColor: '' } };
const document = {
  hidden: false,
  title: '对话测试',
  getElementById: (id) => (id === 'web-ai-local-mcp-resume-pill' ? pillEl : null),
};
const detectCurrentGoogleEmail = () => '';
const scheduleApproveCheck = () => {};
const calls = [];
let nextRegisterReply = {
  ok: true,
  watcher_enabled: true,
  session: {
    delegate_managed: false,
    resume_pending: false,
    delegate_retired: false,
    headless_phase: 'idle',
    headless_resume_count: 2,
    headless_last_resumed_at: 1000,
    foreground_leased: false,
  },
};
let nextLeaseReply = {
  ok: true,
  reason: 'granted',
  lease_id: 'lease12345',
  expires_in: 60,
  session: nextRegisterReply.session,
};
const localBridgePost = async (path, payload) => {
  calls.push({ path, payload });
  if (path === '/activity/watcher/register') return nextRegisterReply;
  if (path === '/activity/watcher/lease') {
    if (payload.action === 'release') return { ok: true, released: true };
    return nextLeaseReply;
  }
  return { ok: false };
};

eval(ownershipBlock + '\n' + updatePillBlock + '\n' + `
(async () => {
  const route = currentResumeRoute();
  // 1. 普通对话托管态默认不可直发，申请前台租约后可直发，释放后收回
  const mode = await reportCurrentSession();
  if (mode !== 'managed') throw new Error('expected managed mode, got ' + mode);
  if (canLocallyAutoResume(route)) throw new Error('should require foreground lease before local resume');
  const acq = await acquireForegroundLease(route);
  if (!acq.ok || !canLocallyAutoResume(route)) throw new Error('foreground lease should unlock local auto-resume');
  await releaseForegroundLease(route, acq.leaseId, false);
  if (canLocallyAutoResume(route)) throw new Error('releasing lease must revoke local auto-resume');

  // 2. 无头处理中持久锁定：即便再次调用 updatePill()（模拟 2.5s finally 回调）也绝不回跳监听中
  markHeadlessRunning(route, 'fp1', 4);
  if (!pillEl.textContent.includes('无头处理中')) throw new Error('expected running pill, got ' + pillEl.textContent);
  updatePill();
  if (!pillEl.textContent.includes('无头处理中')) throw new Error('updatePill must keep locked running state');

  // 3. 服务端先报 running 再报 idle + count 递增 -> 切换「无头已完成 · 点此刷新」
  nextRegisterReply = {
    ok: true,
    watcher_enabled: true,
    session: {
      delegate_managed: false,
      resume_pending: false,
      delegate_retired: false,
      headless_phase: 'running',
      headless_resume_count: 2,
      headless_last_resumed_at: 1000,
    },
  };
  await reportCurrentSession();
  if (headlessSync.phase !== 'running') throw new Error('expected running phase');

  nextRegisterReply = {
    ok: true,
    watcher_enabled: true,
    session: {
      delegate_managed: false,
      resume_pending: false,
      delegate_retired: false,
      headless_phase: 'idle',
      headless_resume_count: 3,
      headless_last_resumed_at: 1080,
    },
  };
  await reportCurrentSession();
  if (headlessSync.phase !== 'ready_refresh') throw new Error('expected ready_refresh, got ' + headlessSync.phase);
  if (!pillEl.textContent.includes('无头已完成')) throw new Error('expected refresh pill, got ' + pillEl.textContent);

  // 4. 用户重新发消息 (resetBackoff=true) 重置同步基线并自动即时刷新胶囊回到监听中
  await reportCurrentSession({ resetBackoff: true });
  if (headlessSync.phase !== 'idle') throw new Error('resetBackoff must reset headlessSync to idle');
  if (!pillEl.textContent.includes('监听中')) throw new Error('resetBackoff must immediately refresh pill to idle, got ' + pillEl.textContent);

  // 5. 服务端仅从 running 回到 idle 且 resume_count/last_resumed_at 未递增（例如只读检查或失败），必须恢复 idle 不得误入 ready_refresh
  nextRegisterReply = {
    ok: true,
    watcher_enabled: true,
    session: {
      delegate_managed: false,
      resume_pending: false,
      delegate_retired: false,
      headless_phase: 'running',
      headless_resume_count: 3,
      headless_last_resumed_at: 1080,
    },
  };
  await reportCurrentSession();
  if (headlessSync.phase !== 'running') throw new Error('expected running before idle without advance');
  nextRegisterReply = {
    ok: true,
    watcher_enabled: true,
    session: {
      delegate_managed: false,
      resume_pending: false,
      delegate_retired: false,
      headless_phase: 'idle',
      headless_resume_count: 3,
      headless_last_resumed_at: 1080,
    },
  };
  await reportCurrentSession();
  if (headlessSync.phase !== 'idle') throw new Error('running->idle without advance must return to idle, got ' + headlessSync.phase);

  // 5b. 未见服务端 running 的瞬态标记超时 12s 后自动解除锁定，不误提示刷新
  markHeadlessRunning(route, 'fp2', 5);
  headlessSync.markedRunningAt = Date.now() - 15000;
  await reportCurrentSession();
  if (headlessSync.phase !== 'idle') throw new Error('stale unconfirmed running must fall back to idle, got ' + headlessSync.phase);

  // 5c. 暂停状态下即便 phase=ready_refresh，点击胶囊也不应触发刷新（代码级防回归校验）
  if (!src.includes("if (enabled && !ev.shiftKey && curRoute && headlessSync.route === curRoute && headlessSync.phase === 'ready_refresh')")) {
    throw new Error('pill click reload guard must require enabled===true');
  }
  if (!src.includes("else if (leaseRes.reason === 'delegate_retired')")) {
    throw new Error('delegate_retired must be handled separately from delegate_managed');
  }
  if (src.includes('headlessSync.baselineCount = bridgeOwnership.headlessResumeCount;')) {
    throw new Error('SPA turn sync reset must keep baselineCount null for next server re-anchor');
  }
  // 5d. 普通前台有草稿时暂停自动续接，绝不静默移交无头代发；含「需要你动手/暂不自动续接」的回复不被兼容正则误触发
  if (!src.includes("updatePill('输入中已暂停续接');") || /if\s*\(hasDraft\)\s*\{\s*useHeadless\s*=\s*true/.test(src)) {
    throw new Error('foreground draft must pause auto-resume instead of handing off to headless');
  }
  const draftBranch = extractBlock("} else if (outcome.reason === 'draft_present') {", "      } else {\\n        updatePill('未找到输入框');");
  if (draftBranch.includes('/activity/watcher/trigger') || /lastHandledFingerprint\s*=/.test(draftBranch)) {
    throw new Error('draft_present branch must never trigger headless handoff or lock lastHandledFingerprint');
  }
  if (!src.includes('function isPageReadyForAutoResume()') || !src.includes("updatePill('等待页面加载完成...');") || !src.includes('drifted_before_send')) {
    throw new Error('userscript must guard slow page loads and verify model lock right before send');
  }
  if (!src.includes('auto_resume_enabled:')) {
    throw new Error('reportCurrentSession must send auto_resume_enabled flag to headless watcher');
  }
  const triggerBody = extractBlock('  async function triggerAutoResume()', '  function isMentionMenuOpen()');
  if (triggerBody.includes("showModelLockBlockedWarning('drifted_before_send')")) {
    throw new Error('triggerAutoResume must delegate drifted_before_send toast to pollLoop without duplicate popup');
  }
  const pageReadyBlock = extractBlock('  function hasPageLoadingIndicator()', '  async function ensureLockedModel(');
  let mockReadyState = 'loading';
  let mockSpinners = [];
  let mockPickerLabel = '';
  const mockReadyDoc = {
    get readyState() { return mockReadyState; },
    getElementById: () => null,
    querySelectorAll: () => mockSpinners,
  };
  const pageGuardFns = new Function(
    'document', 'CONFIG', 'isVisible', 'findComposer', 'getCurrentModelPickerLabel', 'modelLockEnabled', 'modelLockTarget',
    'let pageLoadCompleteAt = 0;\\n' + pageReadyBlock + '\\nreturn { hasPageLoadingIndicator, isPageReadyForAutoResume, isModelHydratingGrace, setAt: (v) => { pageLoadCompleteAt = v; } };'
  )(mockReadyDoc, { pageLoadSettleMs: 3500 }, (el) => el.vis, () => ({}), () => mockPickerLabel, true, 'Pro 高');
  mockSpinners = [
    { vis: true, closest: (s) => s.includes('nav') },
    { vis: true, closest: (s) => s.includes('dialog') },
  ];
  if (pageGuardFns.hasPageLoadingIndicator()) throw new Error('sidebar/dialog spinner must not block main chat');
  mockSpinners.push({ vis: true, closest: () => false });
  if (!pageGuardFns.hasPageLoadingIndicator()) throw new Error('main chat spinner must block auto-resume');
  mockSpinners = [];
  mockReadyState = 'loading';
  if (pageGuardFns.isPageReadyForAutoResume().reason !== 'page_loading') throw new Error('loading readyState must block');
  mockReadyState = 'complete';
  pageGuardFns.setAt(Date.now() - 1000);
  if (pageGuardFns.isPageReadyForAutoResume().reason !== 'page_settling') throw new Error('settling window must block');
  pageGuardFns.setAt(Date.now() - 5000);
  mockPickerLabel = '打开模式选择器，当前模式为“Pro 高”';
  if (!pageGuardFns.isPageReadyForAutoResume().ok) throw new Error('aria-label-only picker must pass once settled');
  pageGuardFns.setAt(0);
  if (!pageGuardFns.isModelHydratingGrace('option_not_found')) throw new Error('option_not_found before load complete must stay in grace');
  pageGuardFns.setAt(Date.now() - 25000);
  if (pageGuardFns.isModelHydratingGrace('option_not_found')) throw new Error('option_not_found after 20s must exit grace');
  const sentinelBlock = extractBlock('  const BLOCKER_PROMPT_RE =', '  function getComposerText(');
  const checkSentinel = new Function('CONFIG', sentinelBlock + '\\nreturn hasStandaloneSentinel;')({ sentinel: '[NEED_MCP_RESUME]' });
  if (checkSentinel('### 需要你动手\\n本轮暂不输出自动续接暗号；下一步请直接回复 继续 @Web AI Local MCP。')) {
    throw new Error('manual instruction with 需要你动手 / 暂不输出自动续接暗号 must not trigger auto-resume');
  }
  if (!checkSentinel('已完成，下一轮自动继续。\\n\\n[NEED_MCP_RESUME]')) {
    throw new Error('standalone [NEED_MCP_RESUME] sentinel must still trigger');
  }

  // 6. 委派会话永远不允许本地直发
  nextRegisterReply = {
    ok: true,
    watcher_enabled: true,
    session: {
      delegate_managed: true,
      resume_pending: false,
      delegate_retired: false,
      headless_phase: 'idle',
      headless_resume_count: 0,
      headless_last_resumed_at: 0,
    },
  };
  await reportCurrentSession();
  foregroundLease = { route, id: 'spoof', expiresAt: Date.now() + 60000 };
  if (canLocallyAutoResume(route)) throw new Error('delegate route must never allow local auto-resume');

  console.log('USERSCRIPT_DIALOGUE_LEASE_OK');
})().catch((err) => { console.error(err); process.exit(1); });
`);
"""
        proc = subprocess.run(
            [node_bin, "-e", harness, str(js_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("USERSCRIPT_DIALOGUE_LEASE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
