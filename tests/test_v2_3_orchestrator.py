"""v2.3.0 自动监工护栏系统（Orchestrator / 落盘前语法门禁 / 同源雷达 / 防死磕 / 提交门禁）单测。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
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
        hooks_engine.reset_action_rule_reminders()
        server.set_permission_mode(self._orig_mode)
        self.tmpdir.cleanup()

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
        self.assertEqual(orch_guard.get_session_snapshot("default")["searched_queries_count"], 0)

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
        self.assertEqual(orch_guard.get_session_snapshot("default")["phase"], "BLOCKED_NEED_USER")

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
        ):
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
        self.assertEqual(orch_guard.get_session_snapshot("default")["phase"], "PLAN")

        # 触发防死磕后，哪怕是 1 行小改动也不走快车道，必须重新提交方案
        blocked_after = _run(server.edit_file(path=str(self.py_file), old_text="return x + 4", new_text="return x + 5"))
        self.assertIn("请先提交方案", blocked_after)

        # 测试连挂 >= 2 次也自动退回 PLAN 态
        self._enter_execute_via_plan([self.py_file])
        orch_guard.record_command_result("default", "pytest -q", 1)
        self.assertEqual(orch_guard.get_session_snapshot("default")["phase"], "EXECUTE")
        msg2 = orch_guard.record_command_result("default", "pytest -q", 1)
        self.assertIn("防死磕触发", msg2)
        self.assertEqual(orch_guard.get_session_snapshot("default")["phase"], "PLAN")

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
        self.assertTrue(orch_guard.get_session_snapshot("default")["has_commit_bypass"])
        orch_guard.consume_commit_bypass("default", 'git commit -m "clear"')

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

        # 4. batch_edit_and_verify 回滚后自动恢复未改状态
        orch_guard.reset_all_sessions()
        _run(server.read_file(path=str(self.py_file)))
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
        self.assertEqual(orch_guard.get_session_snapshot("default")["modified_code_files_count"], 0)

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
        self.assertEqual(orch_guard.get_session_snapshot("default")["modified_code_files_count"], 1)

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
        orch_guard.record_command_result("default", "python3 -m unittest discover -s tests", 0)
        _run(server.work_gate(action="mark_review", passed=True, summary="0 Blocker / 0 Medium / 0 Minor"))
        orch_guard.record_command_result("default", 'git commit -m "done"', 0)
        self.assertEqual(orch_guard.get_session_snapshot("default")["modified_code_files_count"], 0)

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

    def test_open_source_privacy_clean(self):
        """100% 开源隐私解耦校验：公开代码、文档与配置中绝不出现任何私有工具名或端口。"""
        forbidden = ("external-ai", "external_ai", "18000", "external-cli")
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
            text = path.read_text(encoding="utf-8").lower()
            for token in forbidden:
                self.assertNotIn(token, text, f"Forbidden private token {token!r} found in {path}")


if __name__ == "__main__":
    unittest.main()
