import asyncio
from contextlib import contextmanager
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import activity_monitor
import project_memory
import safety
import secrets_guard
import server


def _make_fake_request(
    method: str = "GET",
    path: str = "/activity/doctor",
    headers: dict[str, str] | None = None,
    client_host: str = "127.0.0.1",
    body: bytes = b"",
):
    from starlette.requests import Request

    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": (client_host, 54321),
        "server": ("127.0.0.1", 8765),
    }

    sent = False

    async def _receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, _receive)


@contextmanager
def _workspace_switch_fixture():
    # Keep the fake runtime and requested workspace as siblings, even if the
    # test runner sets TMPDIR under the real MCP source tree. Do not bypass the
    # service-dir protection predicate; model both sides of that boundary.
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        fake_service = root / "mcp-runtime"
        fixture_workspace = root / "candidate-workspace"
        fake_service.mkdir()
        fixture_workspace.mkdir()
        with mock.patch.object(server, "BASE_DIR", fake_service):
            yield fixture_workspace


class TestV21Batch2(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_ws = safety.get_default_workspace()
        self._orig_env_ws = os.environ.get("LOCAL_MCP_WORKSPACE")

    def tearDown(self) -> None:
        safety.set_default_workspace(self._orig_ws)
        if self._orig_env_ws is None:
            os.environ.pop("LOCAL_MCP_WORKSPACE", None)
        else:
            os.environ["LOCAL_MCP_WORKSPACE"] = self._orig_env_ws

    def test_doctor_localhost_ok_and_no_secret_leak(self) -> None:
        fake_secret = "super_secret_mcp_token_doctor_test_987654321"
        secrets_guard.register_runtime_mcp_secret(fake_secret)
        req = _make_fake_request(
            method="GET",
            path="/activity/doctor",
            headers={
                "host": "127.0.0.1:8765",
                "sec-fetch-site": "same-origin",
            },
        )
        resp = asyncio.run(server.activity_doctor(req))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("cache-control"), "no-store")
        data = json.loads(resp.body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertIn("summary", data)
        self.assertIn("checks", data)
        check_ids = {c["id"] for c in data["checks"]}
        self.assertTrue({"python_runtime", "workspace", "mcp_secret", "toolchain", "sandbox", "runtime_state"}.issubset(check_ids))
        self.assertNotIn(fake_secret, resp.body.decode("utf-8"))

    def test_doctor_rejects_remote_tunnel_and_cross_origin(self) -> None:
        # Cloudflare tunnel header
        req_cf = _make_fake_request(
            method="GET",
            path="/activity/doctor",
            headers={"host": "127.0.0.1:8765", "cf-connecting-ip": "1.2.3.4"},
        )
        self.assertEqual(asyncio.run(server.activity_doctor(req_cf)).status_code, 403)

        # LAN client
        req_lan = _make_fake_request(
            method="GET",
            path="/activity/doctor",
            headers={"host": "192.168.1.10:8765"},
            client_host="192.168.1.50",
        )
        self.assertEqual(asyncio.run(server.activity_doctor(req_lan)).status_code, 403)

        # Cross-site browser fetch
        req_xsite = _make_fake_request(
            method="GET",
            path="/activity/doctor",
            headers={"host": "127.0.0.1:8765", "sec-fetch-site": "cross-site"},
        )
        self.assertEqual(asyncio.run(server.activity_doctor(req_xsite)).status_code, 403)

    def test_workspace_hot_switch_updates_all_modules(self) -> None:
        with _workspace_switch_fixture() as target_dir:
            sub_file = target_dir / "demo.py"
            sub_file.write_text("print(1)\n", encoding="utf-8")

            body = json.dumps({"path": str(target_dir)}).encode("utf-8")
            req = _make_fake_request(
                method="POST",
                path="/activity/workspace",
                headers={
                    "host": "127.0.0.1:8765",
                    "origin": "http://127.0.0.1:8765",
                    "content-type": "application/json",
                },
                body=body,
            )
            with mock.patch.object(server, "_get_running_bg_jobs_summary", return_value=[]):
                resp = asyncio.run(server.activity_workspace_switch(req))
            self.assertEqual(resp.status_code, 200)
            data = json.loads(resp.body.decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(data["workspace"], str(target_dir))
            self.assertEqual(safety.get_default_workspace(), target_dir)
            self.assertEqual(safety.DEFAULT_WORKSPACE, target_dir)
            snap = safety.get_workspace_protection_snapshot()
            self.assertEqual(snap.workspace, target_dir)
            self.assertIn(str(target_dir), snap.protected_roots)
            self.assertIn(target_dir, snap.sensitive_rm_cwd)
            self.assertEqual(server._resolve_path(""), target_dir)
            self.assertEqual(server._resolve_path("demo.py"), sub_file)
            self.assertEqual(activity_monitor._shorten_path(str(sub_file)), "demo.py")
            self.assertEqual(project_memory.resolve_project_root(target_dir), target_dir)
            self.assertEqual(os.environ.get("LOCAL_MCP_WORKSPACE"), str(target_dir))

    def test_workspace_hot_switch_validation_and_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            target_dir = Path(tmpdir).resolve()
            regular_file = target_dir / "not_a_dir.txt"
            regular_file.write_text("hi\n", encoding="utf-8")

            def _post(payload: dict, client_host: str = "127.0.0.1", extra_headers: dict | None = None):
                hdrs = {
                    "host": "127.0.0.1:8765",
                    "origin": "http://127.0.0.1:8765",
                    "content-type": "application/json",
                }
                if extra_headers:
                    hdrs.update(extra_headers)
                req = _make_fake_request(
                    method="POST",
                    path="/activity/workspace",
                    headers=hdrs,
                    client_host=client_host,
                    body=json.dumps(payload).encode("utf-8"),
                )
                return asyncio.run(server.activity_workspace_switch(req))

            # Missing / relative / non-existent / file / control chars -> 400
            self.assertEqual(_post({"path": ""}).status_code, 400)
            self.assertEqual(_post({"path": "."}).status_code, 400)
            self.assertEqual(_post({"path": "static"}).status_code, 400)
            self.assertEqual(_post({"path": str(target_dir / "missing_dir")}).status_code, 400)
            self.assertEqual(_post({"path": str(regular_file)}).status_code, 400)
            self.assertEqual(_post({"path": str(target_dir) + "\n"}).status_code, 400)

            # Protected root, BASE_DIR, HOME_DIR & system paths -> 403
            self.assertEqual(_post({"path": "/"}).status_code, 403)
            self.assertEqual(_post({"path": "/etc"}).status_code, 403)
            self.assertEqual(_post({"path": str(server.BASE_DIR)}).status_code, 403)
            self.assertEqual(_post({"path": str(safety.HOME_DIR)}).status_code, 403)

            # Remote / tunnel / cross-origin -> 403
            self.assertEqual(
                _post({"path": str(target_dir)}, extra_headers={"cf-connecting-ip": "8.8.8.8"}).status_code,
                403,
            )
            self.assertEqual(
                _post({"path": str(target_dir)}, client_host="192.168.1.99").status_code,
                403,
            )
            self.assertEqual(
                _post({"path": str(target_dir)}, extra_headers={"origin": "https://evil.example"}).status_code,
                403,
            )

    def test_workspace_fixture_keeps_service_boundary_enforced(self) -> None:
        with _workspace_switch_fixture() as target_dir:
            nested_runtime = server.BASE_DIR / "child"
            nested_runtime.mkdir()
            for blocked in (server.BASE_DIR, server.BASE_DIR.parent, nested_runtime):
                with self.subTest(blocked=blocked):
                    status, result = server._switch_workspace_sync(str(blocked))
                    self.assertEqual(status, 403)
                    self.assertEqual(result["error"], "protected_path")

            with mock.patch.object(server, "_get_running_bg_jobs_summary", return_value=[]):
                status, result = server._switch_workspace_sync(str(target_dir))
            self.assertEqual(status, 200)
            self.assertEqual(result["workspace"], str(target_dir))

    def test_workspace_hot_switch_conflicts_on_bg_jobs_and_active_writes(self) -> None:
        with _workspace_switch_fixture() as target_dir:
            body = json.dumps({"path": str(target_dir)}).encode("utf-8")

            def _make_req():
                return _make_fake_request(
                    method="POST",
                    path="/activity/workspace",
                    headers={
                        "host": "127.0.0.1:8765",
                        "origin": "http://127.0.0.1:8765",
                        "content-type": "application/json",
                    },
                    body=body,
                )

            # Conflict 1: Running background job -> 409
            with mock.patch.object(
                server,
                "_get_running_bg_jobs_summary",
                return_value=[{"job_id": "job-1", "command": "sleep 60", "elapsed": 5}],
            ):
                resp = asyncio.run(server.activity_workspace_switch(_make_req()))
            self.assertEqual(resp.status_code, 409)
            data = json.loads(resp.body.decode("utf-8"))
            self.assertTrue(data["conflict"])
            self.assertEqual(data["reason"], "running_jobs")

            # Conflict 2: Active file write lock held -> 409
            dummy_file = target_dir / "writing.txt"
            with mock.patch.object(server, "_get_running_bg_jobs_summary", return_value=[]):
                with server._get_file_lock(dummy_file):
                    self.assertGreaterEqual(server._get_active_write_ops_count(), 1)
                    resp2 = asyncio.run(server.activity_workspace_switch(_make_req()))
            self.assertEqual(server._get_active_write_ops_count(), 0)
            self.assertEqual(resp2.status_code, 409)
            data2 = json.loads(resp2.body.decode("utf-8"))
            self.assertTrue(data2["conflict"])
            self.assertEqual(data2["reason"], "active_writes")

            # Conflict 3: Repo lock held + release() on unlocked lock must not underflow counter
            with mock.patch.object(server, "_get_running_bg_jobs_summary", return_value=[]):
                with server._get_repo_lock(target_dir):
                    self.assertGreaterEqual(server._get_active_write_ops_count(), 1)
                    resp3 = asyncio.run(server.activity_workspace_switch(_make_req()))
                    unlocked = server._get_file_lock(target_dir / "other.txt")
                    with self.assertRaises(RuntimeError):
                        unlocked.release()
                    self.assertGreaterEqual(server._get_active_write_ops_count(), 1)
            self.assertEqual(server._get_active_write_ops_count(), 0)
            self.assertEqual(resp3.status_code, 409)

    def test_doctor_redacts_watcher_error_before_truncation(self) -> None:
        import secrets_guard

        secret_tok = "super_secret_runtime_token_straddling_80_chars_1234567890"
        long_err = ("x" * 70) + " " + secret_tok + " trailing"
        prev_secret = secrets_guard._RUNTIME_MCP_SECRET
        try:
            secrets_guard.register_runtime_mcp_secret(secret_tok)
            with mock.patch.object(
                server,
                "get_watcher_snapshot",
                return_value={"enabled": True, "last_error": long_err, "sessions": []},
            ):
                report = server._run_environment_doctor()
        finally:
            secrets_guard.register_runtime_mcp_secret(prev_secret)
        watcher_check = next(c for c in report["checks"] if c["id"] == "headless_watcher")
        self.assertNotIn("super_secret", watcher_check["summary"])
        self.assertNotIn("super_secret", watcher_check["detail"])
        self.assertIn("[REDACTED", watcher_check["detail"])

    def test_activity_events_exposes_workspace_only_for_local(self) -> None:
        req_local = _make_fake_request(
            method="GET",
            path="/activity/events",
            headers={"host": "127.0.0.1:8765"},
        )
        resp = asyncio.run(server.activity_events(req_local))
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.body.decode("utf-8"))
        self.assertEqual(data["access_mode"], "local")
        self.assertEqual(data["workspace"], str(safety.get_default_workspace()))

    def test_workspace_pass2_hardening_regressions(self) -> None:
        import skills_scanner

        # 1a. Non-JSON simple Content-Type rejected by same-origin guard (403)
        req_ct = _make_fake_request(
            method="POST",
            path="/activity/workspace",
            headers={
                "host": "127.0.0.1:8765",
                "origin": "http://127.0.0.1:8765",
                "content-type": "text/plain",
            },
            body=json.dumps({"path": "/tmp"}).encode("utf-8"),
        )
        resp_ct_403 = asyncio.run(server.activity_workspace_switch(req_ct))
        self.assertEqual(resp_ct_403.status_code, 403)

        # 1b. Route-level Content-Type guard rejects non-JSON with 415 even if same-origin guard passes
        with mock.patch.object(server, "is_local_only_request", return_value=True):
            resp_ct_415 = asyncio.run(server.activity_workspace_switch(req_ct))
        self.assertEqual(resp_ct_415.status_code, 415)

        # 2. safety.set_default_workspace rejects empty/whitespace, filesystem root, and non-directories
        with self.assertRaises(ValueError):
            safety.set_default_workspace("")
        with self.assertRaises(ValueError):
            safety.set_default_workspace("   ")
        with self.assertRaises(ValueError):
            safety.set_default_workspace("/")
        with self.assertRaises(ValueError):
            safety.set_default_workspace("/nonexistent_mcp_ws_123456")

        # 3. Symlinked workspace matching in activity_monitor + validate_command protection update + memory write & restart 409
        with _workspace_switch_fixture() as fixture_workspace:
            real_ws = (fixture_workspace / "real_ws").resolve()
            proj = real_ws / "demo_proj"
            proj.mkdir(parents=True)
            (proj / "AGENTS.md").write_text("# demo\n", encoding="utf-8")
            link_ws = fixture_workspace / "link_ws"
            link_ws.symlink_to(real_ws)

            with mock.patch.object(server, "_get_running_bg_jobs_summary", return_value=[]):
                # Memory write lock held -> 409
                with project_memory._MEMORY_WRITE_LOCK:
                    req_mem = _make_fake_request(
                        method="POST",
                        path="/activity/workspace",
                        headers={
                            "host": "127.0.0.1:8765",
                            "origin": "http://127.0.0.1:8765",
                            "content-type": "application/json",
                        },
                        body=json.dumps({"path": str(link_ws)}).encode("utf-8"),
                    )
                    resp_mem = asyncio.run(server.activity_workspace_switch(req_mem))
                self.assertEqual(resp_mem.status_code, 409)

                # Restart pending -> 409
                with mock.patch.object(server, "_RESTART_PENDING", True):
                    resp_rst = asyncio.run(server.activity_workspace_switch(req_mem))
                self.assertEqual(resp_rst.status_code, 409)

                # Switch via symlink -> succeeds and resolves to real_ws
                resp_ok = asyncio.run(server.activity_workspace_switch(req_mem))
                self.assertEqual(resp_ok.status_code, 200)

            # activity_monitor resolves symlinked path against real_ws
            sym_file = str(link_ws / "demo_proj" / "main.py")
            self.assertEqual(activity_monitor._shorten_path(sym_file), "demo_proj/main.py")
            self.assertEqual(activity_monitor._infer_project_key(sym_file), "demo_proj")

            # safety.validate_command protects the new workspace against rm -rf .
            blocked = safety.validate_command("rm -rf .", cwd=real_ws)
            self.assertIsNotNone(blocked)

            # skills_scanner.discover_all picks up the hot-switched workspace dynamically
            _, guides = skills_scanner.discover_all(include_builtin=False)
            guide_names = {g.name for g in guides}
            self.assertIn("demo_proj/AGENTS.md", guide_names)


if __name__ == "__main__":
    unittest.main()
