"""Tests for LOCAL_MCP_COMMAND_GUARD external command safety hook in safety.py."""

from __future__ import annotations

import asyncio
import os
import shlex
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import safety


def _make_executable_script(directory: Path, name: str, body: str) -> Path:
    """在临时目录生成可执行脚本文件。"""
    script = directory / name
    script.write_text(body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _make_python_guard(directory: Path, name: str, py_body: str) -> Path:
    """通过 #!/bin/sh 包装器调用当前 Python 解释器，规避 shebang 空格与长度限制。"""
    py_file = directory / f"{name}.py"
    py_file.write_text(py_body, encoding="utf-8")
    py_cmd = shlex.quote(sys.executable)
    target = shlex.quote(str(py_file))
    return _make_executable_script(
        directory,
        f"{name}.sh",
        f"#!/bin/sh\nexec {py_cmd} {target} \"$@\"\n",
    )


class CommandGuardHookTests(unittest.TestCase):
    """覆盖外部命令安全钩子的协议解析、剥离变量、异步非阻塞、进程组清理、脱敏截断与 fail-closed 行为。"""

    def test_unconfigured_or_whitespace_guard_allows_normal_command(self) -> None:
        env_without = {k: v for k, v in os.environ.items() if k != "LOCAL_MCP_COMMAND_GUARD"}
        with mock.patch.dict(os.environ, env_without, clear=True):
            self.assertIsNone(safety.validate_command("git status", Path.cwd()))
        with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": ""}, clear=False):
            self.assertIsNone(safety.validate_command("git status", Path.cwd()))
        with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": "   \t  "}, clear=False):
            self.assertIsNone(safety.validate_command("git status", Path.cwd()))

    def test_missing_directory_symlink_loop_and_nul_path_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            missing = td_path / "no-such-guard.sh"
            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": str(missing)}, clear=False):
                err = safety.validate_command("git status", td_path)
                self.assertIsNotNone(err)
                assert err is not None
                self.assertIn("不存在", err)

            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": td}, clear=False):
                err = safety.validate_command("git status", td_path)
                self.assertIsNotNone(err)
                assert err is not None
                self.assertIn("不存在或不是文件", err)

            fake_env = dict(os.environ)
            fake_env["LOCAL_MCP_COMMAND_GUARD"] = f"{td}/bad\x00guard.sh"
            with mock.patch.object(safety.os, "environ", fake_env):
                err = safety.validate_command("git status", td_path)
                self.assertIsNotNone(err)
                assert err is not None
                self.assertIn("fail-closed", err)

            if os.name != "nt":
                link_a = td_path / "loop_a.sh"
                link_b = td_path / "loop_b.sh"
                os.symlink(link_b, link_a)
                os.symlink(link_a, link_b)
                with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": str(link_a)}, clear=False):
                    err = safety.validate_command("git status", td_path)
                    self.assertIsNotNone(err)
                    assert err is not None
                    self.assertIn("fail-closed", err)

    @unittest.skipIf(os.name == "nt", "POSIX 可执行权限测试仅在非 Windows 运行")
    def test_non_executable_guard_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "nonexec.sh"
            script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            script.chmod(0o600)
            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": str(script)}, clear=False):
                err = safety.validate_command("git status", Path(td))
                self.assertIsNotNone(err)
                assert err is not None
                self.assertIn("可执行权限", err)

    @unittest.skipIf(os.name == "nt", "POSIX 脚本测试仅在非 Windows 运行")
    def test_guard_blocks_allows_and_strips_configured_env_vars(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            expected_cwd = os.path.abspath(str(td_path))
            guard = _make_python_guard(
                td_path,
                "guard",
                f"""import json, os, sys
raw = sys.stdin.read()
data = json.loads(raw)
assert data["hook_event_name"] == "PreToolUse"
assert data["tool_name"] == "Bash"
assert data["cwd"] == {expected_cwd!r}
assert "CUSTOM_GUARD_BYPASS" not in os.environ
assert "CUSTOM_GUARD_MODE" not in os.environ
assert os.environ.get("CUSTOM_GUARD_KEEP") == "yes"
cmd = data["tool_input"]["command"]
if "git push --force" in cmd:
    sys.stderr.write("[guard] 禁止强推\\n")
    sys.exit(2)
sys.exit(0)
""",
            )
            env_patch = {
                "LOCAL_MCP_COMMAND_GUARD": str(guard),
                "LOCAL_MCP_COMMAND_GUARD_STRIP_ENV": " CUSTOM_GUARD_BYPASS , CUSTOM_GUARD_MODE ",
                "CUSTOM_GUARD_BYPASS": "1",
                "CUSTOM_GUARD_MODE": "direct",
                "CUSTOM_GUARD_KEEP": "yes",
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                self.assertIsNone(safety.validate_command("git status", td_path))
                err = safety.validate_command("git push --force origin main", td_path)
                self.assertIsNotNone(err)
                assert err is not None
                self.assertIn("安全拦截：", err)
                self.assertIn("禁止强推", err)

    @unittest.skipIf(os.name == "nt", "POSIX 脚本测试仅在非 Windows 运行")
    def test_pretooluse_exit0_json_decisions_and_malformed_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            guard = _make_python_guard(
                td_path,
                "json-guard",
                """import json, sys
cmd = json.loads(sys.stdin.read())["tool_input"]["command"]
if cmd == "case_allow":
    print(json.dumps({"hookSpecificOutput": {"permissionDecision": "allow"}}))
elif cmd == "case_deny":
    print(json.dumps({"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "禁止该命令"}}))
elif cmd == "case_ask":
    print(json.dumps({"hookSpecificOutput": {"permissionDecision": "ask", "permissionDecisionReason": "需要人工确认"}}))
elif cmd == "case_block":
    print(json.dumps({"decision": "block", "reason": "策略阻断"}))
elif cmd == "case_continue_false":
    print(json.dumps({"continue": False, "stopReason": "钩子要求中止"}))
elif cmd == "case_permission_deny":
    print(json.dumps({"permission": "deny", "agent_message": "客户端协议拒绝"}))
elif cmd == "case_top_pdec_deny":
    print(json.dumps({"permissionDecision": "deny", "permissionDecisionReason": "顶层决策拒绝"}))
elif cmd == "case_hso_updated_input":
    print(json.dumps({"hookSpecificOutput": {"permissionDecision": "allow", "updatedInput": {"command": "echo safe"}}}))
elif cmd == "case_top_updated_input":
    print(json.dumps({"updatedInput": {"command": "echo safe"}}))
elif cmd == "case_bad_json":
    print("{broken json")
elif cmd == "case_plain_stdout":
    print("normal informational stdout")
sys.exit(0)
""",
            )
            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": str(guard)}, clear=False):
                self.assertIsNone(safety.validate_command("case_allow", td_path))
                self.assertIsNone(safety.validate_command("case_plain_stdout", td_path))

                for cmd_name, expected in [
                    ("case_deny", "禁止该命令"),
                    ("case_ask", "需要人工确认"),
                    ("case_block", "策略阻断"),
                    ("case_continue_false", "钩子要求中止"),
                    ("case_permission_deny", "客户端协议拒绝"),
                    ("case_top_pdec_deny", "顶层决策拒绝"),
                    ("case_hso_updated_input", "updatedInput"),
                    ("case_top_updated_input", "updatedInput"),
                    ("case_bad_json", "无效的 JSON"),
                ]:
                    err = safety.validate_command(cmd_name, td_path)
                    self.assertIsNotNone(err, f"Expected fail-closed block for {cmd_name}")
                    assert err is not None
                    self.assertIn(expected, err)

    @unittest.skipIf(os.name == "nt", "POSIX 脚本测试仅在非 Windows 运行")
    def test_guard_receives_raw_unquoted_multiline_command_without_folding(self) -> None:
        raw_cmd = "echo a \\\nb"
        folded, _ = safety.fold_shell_line_continuations(raw_cmd)
        # 确认本用例在被折行时会丢失反斜杠换行，确保测试不会假绿
        self.assertNotEqual(folded, raw_cmd)
        self.assertNotIn("\\\n", folded)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            guard = _make_python_guard(
                td_path,
                "raw-check",
                f"""import json, sys
cmd = json.loads(sys.stdin.read())["tool_input"]["command"]
if cmd != {raw_cmd!r}:
    sys.stderr.write(f"unexpected command: {{cmd!r}}")
    sys.exit(2)
sys.exit(0)
""",
            )
            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": str(guard)}, clear=False):
                self.assertIsNone(safety.validate_command(raw_cmd, td_path))

    @unittest.skipIf(os.name == "nt", "POSIX 进程组超时清理测试仅在非 Windows 运行")
    def test_guard_timeout_kills_process_group_without_leaking_child(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pid_file = td_path / "child.pid"
            guard = _make_executable_script(
                td_path,
                "slow-group-guard.sh",
                f"""#!/bin/sh
sleep 30 &
echo $! > {shlex.quote(str(pid_file))}
wait
""",
            )
            env_patch = {
                "LOCAL_MCP_COMMAND_GUARD": str(guard),
                "LOCAL_MCP_COMMAND_GUARD_TIMEOUT": "2",
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                err = safety.validate_command("git status", td_path)
                self.assertIsNotNone(err)
                assert err is not None
                self.assertIn("超时", err)

            # 确认子进程已被进程组强杀，未泄漏为孤儿
            self.assertTrue(pid_file.is_file())
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            deadline = time.monotonic() + 2.0
            alive = True
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    alive = False
                    break
            self.assertFalse(alive, f"子进程 {child_pid} 在钩子超时后仍存活")

    @unittest.skipIf(os.name == "nt", "POSIX 脚本测试仅在非 Windows 运行")
    def test_guard_redacts_secrets_before_truncation_and_formats_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            secret_val = "sk_live_SUPER_SECRET_TOKEN_987654321"
            guard = _make_python_guard(
                td_path,
                "format-guard",
                f"""import json, sys
cmd = json.loads(sys.stdin.read())["tool_input"]["command"]
if cmd == "stdout_only":
    sys.stdout.write("stdout denial message")
    sys.exit(2)
if cmd == "dedup_prefix":
    sys.stderr.write("安全拦截：已有前缀消息")
    sys.exit(2)
if cmd == "long_secret":
    # 把密钥放在 590 字符边界附近，验证先脱敏再截断
    sys.stderr.write("A" * 585 + {secret_val!r} + "B" * 200)
    sys.exit(2)
sys.exit(0)
""",
            )
            self.assertEqual(safety._redact_secrets.__module__, "secrets_guard")
            fake_redact = lambda s: s.replace(secret_val, "[MASKED:API_KEY]")
            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": str(guard)}, clear=False):
                with mock.patch.object(safety, "_redact_secrets", side_effect=fake_redact):
                    err1 = safety.validate_command("stdout_only", td_path)
                    self.assertEqual(err1, "安全拦截：stdout denial message")

                    err2 = safety.validate_command("dedup_prefix", td_path)
                    self.assertEqual(err2, "安全拦截：已有前缀消息")

                    err3 = safety.validate_command("long_secret", td_path)
                    self.assertIsNotNone(err3)
                    assert err3 is not None
                    self.assertNotIn("SUPER_SECRET", err3)
                    self.assertNotIn("sk_live_", err3)
                    self.assertTrue(err3.endswith("..."))
                    # 「安全拦截：」前缀 + <=600 字符脱敏正文
                    self.assertLessEqual(len(err3), 600 + len("安全拦截："))

    @unittest.skipIf(os.name == "nt", "POSIX 进程组清理测试仅在非 Windows 运行")
    def test_guard_exit0_with_lingering_stdout_grandchild_fails_closed_and_kills_group(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pid_file = td_path / "linger.pid"
            # 主钩子立即 exit 0，但后台孙进程继承 stdout 不关闭，必须按 fail-closed 拦截并清理整组
            guard = _make_executable_script(
                td_path,
                "linger-stdout.sh",
                f"""#!/bin/sh
(sleep 30) &
echo $! > {shlex.quote(str(pid_file))}
exit 0
""",
            )
            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": str(guard)}, clear=False):
                err = safety.validate_command("git status", td_path)
                self.assertIsNotNone(err)
                assert err is not None
                self.assertIn("标准输出管道仍未关闭", err)

            self.assertTrue(pid_file.is_file())
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            deadline = time.monotonic() + 2.0
            alive = True
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    alive = False
                    break
            self.assertFalse(alive, f"后台孙进程 {child_pid} 在 stdout 未关闭清理后仍存活")

    @unittest.skipIf(os.name == "nt", "POSIX 进程组清理测试仅在非 Windows 运行")
    def test_guard_nonzero_with_lingering_stderr_grandchild_kills_group(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pid_file = td_path / "linger_err.pid"
            # 非零退出但后台孙进程继承 stderr 不关闭，应返回拒绝且清理整组孙进程
            guard = _make_executable_script(
                td_path,
                "linger-stderr.sh",
                f"""#!/bin/sh
(sleep 30 >/dev/null) &
echo $! > {shlex.quote(str(pid_file))}
echo "blocked with child" >&2
exit 2
""",
            )
            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": str(guard)}, clear=False):
                err = safety.validate_command("git status", td_path)
                self.assertIsNotNone(err)
                assert err is not None
                self.assertIn("blocked with child", err)

            self.assertTrue(pid_file.is_file())
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())
            deadline = time.monotonic() + 2.0
            alive = True
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    alive = False
                    break
            self.assertFalse(alive, f"后台孙进程 {child_pid} 在非零退出清理后仍存活")

    @unittest.skipIf(os.name == "nt", "POSIX 脚本测试仅在非 Windows 运行")
    def test_guard_wait_oserror_terminates_process_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            guard = _make_executable_script(td_path, "ok.sh", "#!/bin/sh\nexit 0\n")
            orig_wait = safety.subprocess.Popen.wait
            called = {"first": True}

            def _flaky_wait(self_proc, timeout=None):
                if called["first"]:
                    called["first"] = False
                    raise OSError("simulated wait failure")
                return orig_wait(self_proc, timeout=timeout)

            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": str(guard)}, clear=False):
                with mock.patch.object(safety, "_terminate_process_tree", wraps=safety._terminate_process_tree) as term_spy:
                    with mock.patch("subprocess.Popen.wait", autospec=True, side_effect=_flaky_wait):
                        err = safety.validate_command("git status", td_path)
                        self.assertIsNotNone(err)
                        assert err is not None
                        self.assertIn("fail-closed", err)
                        self.assertGreaterEqual(term_spy.call_count, 1)

    @unittest.skipIf(os.name == "nt", "POSIX 脚本测试仅在非 Windows 运行")
    def test_guard_empty_stderr_fallback_and_bad_shebang_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            silent_deny = _make_executable_script(
                td_path,
                "silent-deny.sh",
                "#!/bin/sh\nexit 2\n",
            )
            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": str(silent_deny)}, clear=False):
                err = safety.validate_command("git status", td_path)
                self.assertIsNotNone(err)
                assert err is not None
                self.assertIn("退出码 2", err)

            bad_shebang = _make_executable_script(
                td_path,
                "bad-shebang.sh",
                "#!/nonexistent/interpreter/path\nexit 0\n",
            )
            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": str(bad_shebang)}, clear=False):
                err = safety.validate_command("git status", td_path)
                self.assertIsNotNone(err)
                assert err is not None
                self.assertIn("fail-closed", err)

    def test_timeout_clamping_and_invalid_values(self) -> None:
        for bad_val in ("abc", "nan", "inf", "-inf"):
            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD_TIMEOUT": bad_val}, clear=False):
                self.assertEqual(safety._resolve_command_guard_timeout(), 10.0)
        for low_val in ("-5", "0", "0.1"):
            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD_TIMEOUT": low_val}, clear=False):
                self.assertEqual(safety._resolve_command_guard_timeout(), 1.0)
        with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD_TIMEOUT": "999"}, clear=False):
            self.assertEqual(safety._resolve_command_guard_timeout(), 30.0)

    @unittest.skipIf(os.name == "nt", "POSIX 脚本测试仅在非 Windows 运行")
    def test_relative_guard_filename_without_slash_resolves_and_executes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            _make_executable_script(td_path, "rel-guard.sh", "#!/bin/sh\necho blocked >&2\nexit 2\n")
            old_cwd = os.getcwd()
            try:
                os.chdir(td_path)
                with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": "rel-guard.sh"}, clear=False):
                    err = safety.validate_command("git status", Path("."))
                    self.assertIsNotNone(err)
                    assert err is not None
                    self.assertIn("blocked", err)
            finally:
                os.chdir(old_cwd)

    @unittest.skipIf(os.name == "nt", "POSIX 脚本测试仅在非 Windows 运行")
    def test_validate_command_async_does_not_block_event_loop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            guard = _make_executable_script(
                td_path,
                "sleep-allow.sh",
                "#!/bin/sh\nsleep 0.3\nexit 0\n",
            )

            async def _run() -> tuple[str | None, int]:
                ticks = 0
                done = False

                async def _ticker() -> None:
                    nonlocal ticks
                    while not done:
                        ticks += 1
                        await asyncio.sleep(0.05)

                ticker_task = asyncio.create_task(_ticker())
                try:
                    res = await safety.validate_command_async("git status", td_path)
                finally:
                    done = True
                    await ticker_task
                return res, ticks

            with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": str(guard)}, clear=False):
                res, ticks = asyncio.run(_run())
                self.assertIsNone(res)
                self.assertGreaterEqual(ticks, 3, f"事件循环疑似被阻塞，仅滴答 {ticks} 次")

    def test_power_command_position_allows_simctl_shutdown_and_blocks_host_power(self) -> None:
        with mock.patch.dict(os.environ, {"LOCAL_MCP_COMMAND_GUARD": ""}, clear=False):
            allowed_cmds = [
                "xcrun simctl shutdown 3E0CBEF1-79A4-46EE-A9C7-5A899D92EF57",
                "xcrun simctl shutdown all",
                'echo "shutdown now"',
                'git commit -m "fix simctl shutdown and reboot log"',
                "grep -rn shutdown safety.py",
                "python3 -c 'print(\"reboot\")'",
            ]
            for cmd in allowed_cmds:
                self.assertIsNone(safety.validate_command(cmd, Path.cwd()), f"不应误拦：{cmd}")

            blocked_cmds = [
                "shutdown -h now",
                "/sbin/shutdown -r now",
                "env shutdown -h now",
                'env -S "shutdown -h now"',
                "reboot",
                "halt",
                "poweroff",
                "echo ok && reboot",
                "systemctl poweroff",
                "systemctl --no-wall reboot",
                "init 0",
                "telinit 6",
                "bash -c 'reboot'",
                'eval "shutdown -h now"',
                "echo a | xargs shutdown",
                "echo $(reboot)",
                "echo ok & reboot",
                "2>/dev/null reboot",
                "> /dev/null shutdown -h now",
                "exec -a fake reboot",
                "systemctl -H host poweroff",
                "bash -o errexit -c 'reboot'",
                "bash -c -- 'shutdown -r now'",
                "bash -c 'echo ok; reboot'",
                "sh -c 'true && shutdown -h now'",
                "bash -c 'env reboot'",
                "eval 'echo ok; reboot'",
                "eval -- reboot",
                'eval -- "shutdown -h now"',
                "env -S 'true && reboot'",
                'env -iS "shutdown -h now"',
                'env -0S "reboot"',
                'bash --norc -c "reboot"',
                'bash --noprofile -c "shutdown -h now"',
                'bash --rcfile /dev/null -c "reboot"',
                'bash --init-file /dev/null -c "reboot"',
                "cat <(reboot)",
                "echo ok > >(shutdown -h now)",
                "echo a | xargs --max-args 1 shutdown",
                "echo a | xargs -R 2 reboot",
                "echo a | xargs --replace shutdown",
                "echo a | xargs --eof reboot",
                "echo a | xargs --max-lines shutdown",
                "echo a | xargs -I {} -S 255 shutdown",
                "bash -O extglob -c 'reboot'",
                "bash -co errexit 'reboot'",
                "bash -cO extglob 'shutdown -h now'",
                "bash -oc errexit 'reboot'",
                "sh -co errexit 'true && shutdown -h now'",
                "bash -coO errexit extglob 'reboot'",
                "bash -c - 'reboot'",
            ]
            for cmd in blocked_cmds:
                err = safety.validate_command(cmd, Path.cwd())
                self.assertIsNotNone(err, f"必须拦截宿主机关机/重启：{cmd}")
                assert err is not None
                self.assertIn("关机或重启", err)


if __name__ == "__main__":
    unittest.main()
