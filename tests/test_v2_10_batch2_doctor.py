"""Unit tests for v2.10 Batch 2: enhanced doctor checks (tunnel_config, runtime_sync, chrome_cdp)."""

from __future__ import annotations

import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mcp_server import doctor
import server


def _run_doctor_minimal(
    *,
    base_dir: Path,
    workspace: Path,
    watcher: dict | None = None,
) -> dict:
    return doctor.run_environment_doctor(
        base_dir=base_dir,
        server_version="2.10.0",
        bind_host="127.0.0.1",
        bind_port=8765,
        restart_pending=False,
        get_default_workspace_fn=lambda: workspace,
        get_sandbox_status_fn=lambda: {"supported": False, "enabled": False},
        get_running_bg_jobs_fn=lambda: [],
        get_pending_approvals_fn=lambda: [],
        get_active_write_ops_fn=lambda: 0,
        get_permission_mode_fn=lambda: "auto",
        get_watcher_snapshot_fn=lambda: watcher or {"enabled": False, "last_error": "", "sessions": []},
        get_delegate_snapshot_fn=None,
    )


def _find_check(report: dict, check_id: str) -> dict:
    for item in report.get("checks", []):
        if item.get("id") == check_id:
            return item
    raise AssertionError(f"Check {check_id!r} not found in report")


class TestDoctorBatch2TunnelConfig(unittest.TestCase):
    def test_tunnel_disabled_modes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for val in ("none", "off", "disabled"):
                with mock.patch.dict(os.environ, {"MCP_TUNNEL_PROVIDER": val}, clear=False):
                    rep = _run_doctor_minimal(base_dir=root, workspace=root)
                chk = _find_check(rep, "tunnel_config")
                self.assertEqual(chk["status"], "ok")

    def test_cloudflare_never_leaks_config_or_token_values(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            cf_dir = fake_home / ".cloudflared"
            cf_dir.mkdir(parents=True)
            secret_url = "https://secret-tunnel-hostname.example.com"
            secret_token = "eyJhIjoiU0VDUkVUX1RPS0VOX1ZBTFVFXzEyMzQ1In0="
            (cf_dir / "config.yml").write_text(
                f"tunnel: my-secret-tunnel-id\ncredentials-file: /secret/path.json\nhostname: {secret_url}\n",
                encoding="utf-8",
            )
            env = {
                "MCP_TUNNEL_PROVIDER": "cloudflare",
                "CLOUDFLARED_TUNNEL_TOKEN": secret_token,
                "MCP_TUNNEL_NAME": "private-named-tunnel-xyz",
            }
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                Path, "home", return_value=fake_home
            ), mock.patch.object(doctor.shutil, "which", return_value="/usr/local/bin/cloudflared"):
                rep = _run_doctor_minimal(base_dir=root, workspace=root)
            chk = _find_check(rep, "tunnel_config")
            self.assertEqual(chk["status"], "ok")
            blob = f"{chk['summary']} {chk['detail']}"
            self.assertNotIn(secret_url, blob)
            self.assertNotIn(secret_token, blob)
            self.assertNotIn("private-named-tunnel-xyz", blob)
            self.assertNotIn("my-secret-tunnel-id", blob)

    def test_cloudflare_missing_binary_warns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with mock.patch.dict(os.environ, {"MCP_TUNNEL_PROVIDER": "cloudflare"}, clear=False), mock.patch.object(
                doctor.shutil, "which", return_value=None
            ):
                rep = _run_doctor_minimal(base_dir=root, workspace=root)
            chk = _find_check(rep, "tunnel_config")
            self.assertEqual(chk["status"], "warn")

    def test_tailscale_and_unknown_provider(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with mock.patch.dict(os.environ, {"MCP_TUNNEL_PROVIDER": "tailscale"}, clear=False), mock.patch.object(
                doctor.shutil, "which", return_value="/usr/local/bin/tailscale"
            ):
                rep_ok = _run_doctor_minimal(base_dir=root, workspace=root)
            self.assertEqual(_find_check(rep_ok, "tunnel_config")["status"], "ok")

            with mock.patch.dict(os.environ, {"MCP_TUNNEL_PROVIDER": "tailscale"}, clear=False), mock.patch.object(
                doctor.shutil, "which", return_value=None
            ):
                rep_warn = _run_doctor_minimal(base_dir=root, workspace=root)
            self.assertEqual(_find_check(rep_warn, "tunnel_config")["status"], "warn")

            with mock.patch.dict(os.environ, {"MCP_TUNNEL_PROVIDER": "ngrok"}, clear=False):
                rep_unk = _run_doctor_minimal(base_dir=root, workspace=root)
            self.assertEqual(_find_check(rep_unk, "tunnel_config")["status"], "warn")


class TestDoctorBatch2RuntimeSync(unittest.TestCase):
    def test_unset_sync_source_is_ok(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with mock.patch.dict(os.environ, {"LOCAL_MCP_SYNC_SOURCE_DIR": ""}, clear=False):
                rep = _run_doctor_minimal(base_dir=root, workspace=root)
            chk = _find_check(rep, "runtime_sync")
            self.assertEqual(chk["status"], "ok")

    def test_in_sync_and_drifted_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src = tmp / "src_repo"
            dst = tmp / "runtime_dir"
            (src / "mcp_server").mkdir(parents=True)
            (dst / "mcp_server").mkdir(parents=True)
            (src / "server.py").write_text("print('v1')\n", encoding="utf-8")
            (dst / "server.py").write_text("print('v1')\n", encoding="utf-8")
            (src / "mcp_server" / "doctor.py").write_text("x = 1\n", encoding="utf-8")
            (dst / "mcp_server" / "doctor.py").write_text("x = 1\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"LOCAL_MCP_SYNC_SOURCE_DIR": str(src)}, clear=False):
                rep_ok = _run_doctor_minimal(base_dir=dst, workspace=dst)
            chk_ok = _find_check(rep_ok, "runtime_sync")
            self.assertEqual(chk_ok["status"], "ok")
            self.assertIn("2 个文件", chk_ok["summary"])

            # Introduce 1 drifted file + 1 missing file in runtime
            (src / "mcp_server" / "doctor.py").write_text("x = 2\n", encoding="utf-8")
            (src / "mcp_server" / "new_mod.py").write_text("y = 3\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"LOCAL_MCP_SYNC_SOURCE_DIR": str(src)}, clear=False):
                rep_drift = _run_doctor_minimal(base_dir=dst, workspace=dst)
            chk_drift = _find_check(rep_drift, "runtime_sync")
            self.assertEqual(chk_drift["status"], "warn")
            self.assertIn("1 个文件漂移", chk_drift["summary"])
            self.assertIn("1 个未同步", chk_drift["summary"])
            self.assertIn("mcp_server/doctor.py", chk_drift["detail"])


class TestDoctorBatch2ChromeCdp(unittest.TestCase):
    def test_disabled_when_no_port_configured_does_not_probe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = {
                "MCP_CHROME_CDP_HOST": "",
                "CHROME_CDP_HOST": "",
                "MCP_CHROME_CDP_PORT": "",
                "CHROME_CDP_PORT": "",
            }
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                doctor, "_probe_loopback_tcp", side_effect=AssertionError("must not probe when disabled")
            ):
                rep = _run_doctor_minimal(base_dir=root, workspace=root)
            chk = _find_check(rep, "chrome_cdp")
            self.assertEqual(chk["status"], "ok")

    def test_non_loopback_host_is_rejected_without_network_probe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for host in ("0.0.0.0", "192.168.1.5", "example.com"):
                env = {
                    "MCP_CHROME_CDP_HOST": host,
                    "MCP_CHROME_CDP_PORT": "9222",
                }
                with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                    doctor, "_probe_loopback_tcp", side_effect=AssertionError("must not probe non-loopback")
                ):
                    rep = _run_doctor_minimal(base_dir=root, workspace=root)
                chk = _find_check(rep, "chrome_cdp")
                self.assertEqual(chk["status"], "warn")
                self.assertIn("拒绝探测", chk["summary"])

    def test_loopback_reachable_and_unreachable_ports(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            open_port = srv.getsockname()[1]
            try:
                env_open = {
                    "MCP_CHROME_CDP_HOST": "127.0.0.1",
                    "MCP_CHROME_CDP_PORT": str(open_port),
                }
                with mock.patch.dict(os.environ, env_open, clear=False):
                    rep_open = _run_doctor_minimal(base_dir=root, workspace=root)
                chk_open = _find_check(rep_open, "chrome_cdp")
                self.assertEqual(chk_open["status"], "ok")
                self.assertIn(str(open_port), chk_open["summary"])
            finally:
                srv.close()

            # Now port is closed -> should warn cleanly within timeout
            with mock.patch.dict(os.environ, env_open, clear=False):
                rep_closed = _run_doctor_minimal(base_dir=root, workspace=root)
            chk_closed = _find_check(rep_closed, "chrome_cdp")
            self.assertEqual(chk_closed["status"], "warn")

    def test_invalid_port_warns_without_probe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for bad in ("abc", "0", "70000", "9_222", "-1"):
                env = {"MCP_CHROME_CDP_HOST": "", "MCP_CHROME_CDP_PORT": bad}
                with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                    doctor, "_probe_loopback_tcp", side_effect=AssertionError("must not probe invalid port")
                ):
                    rep = _run_doctor_minimal(base_dir=root, workspace=root)
                self.assertEqual(_find_check(rep, "chrome_cdp")["status"], "warn")

    def test_ipv6_loopback_and_hardened_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. ::1 forwards host="::1" to _probe_loopback_tcp
            env_v6 = {"MCP_CHROME_CDP_HOST": "::1", "MCP_CHROME_CDP_PORT": "9222"}
            with mock.patch.dict(os.environ, env_v6, clear=False), mock.patch.object(
                doctor, "_probe_loopback_tcp", return_value=True
            ) as m_probe:
                rep_v6 = _run_doctor_minimal(base_dir=root, workspace=root)
            m_probe.assert_called_once_with(9222, host="::1")
            self.assertEqual(_find_check(rep_v6, "chrome_cdp")["status"], "ok")
            self.assertIn("[::1]:9222", _find_check(rep_v6, "chrome_cdp")["summary"])

            # 2. Path.home() RuntimeError + whitespace provider + CLOUDFLARED_CONFIG never crash or leak
            custom_cfg = root / "secret_cf_cfg.yml"
            custom_cfg.write_text("tunnel: super-secret-id\n", encoding="utf-8")
            env_cf = {
                "MCP_TUNNEL_PROVIDER": "   ",
                "CLOUDFLARED_CONFIG": str(custom_cfg),
            }
            with mock.patch.dict(os.environ, env_cf, clear=False), mock.patch.object(
                Path, "home", side_effect=RuntimeError("no home")
            ), mock.patch.object(doctor.shutil, "which", return_value="/usr/local/bin/cloudflared"):
                rep_cf = _run_doctor_minimal(base_dir=root, workspace=root)
            chk_cf = _find_check(rep_cf, "tunnel_config")
            self.assertEqual(chk_cf["status"], "ok")
            self.assertNotIn("secret_cf_cfg.yml", chk_cf["summary"] + chk_cf["detail"])
            self.assertNotIn("super-secret-id", chk_cf["summary"] + chk_cf["detail"])

            # 3. runtime_sync detects destination symlink safely as unsafe/warn
            src = root / "src"
            dst = root / "dst"
            src.mkdir()
            dst.mkdir()
            (src / "server.py").write_text("x = 1\n", encoding="utf-8")
            target_outside = root / "outside.py"
            target_outside.write_text("x = 1\n", encoding="utf-8")
            (dst / "server.py").symlink_to(target_outside)
            with mock.patch.dict(os.environ, {"LOCAL_MCP_SYNC_SOURCE_DIR": str(src)}, clear=False):
                rep_sym = _run_doctor_minimal(base_dir=dst, workspace=dst)
            chk_sym = _find_check(rep_sym, "runtime_sync")
            self.assertEqual(chk_sym["status"], "warn")
            self.assertIn("符号链接", chk_sym["summary"])

            # 4. _probe_loopback_tcp handles bad arguments safely
            self.assertFalse(doctor._probe_loopback_tcp("not-a-port"))  # type: ignore[arg-type]
            self.assertFalse(doctor._probe_loopback_tcp(0))

    def test_server_wrapper_includes_new_checks(self) -> None:
        rep = server._run_environment_doctor()
        ids = {c.get("id") for c in rep.get("checks", [])}
        self.assertTrue({"tunnel_config", "runtime_sync", "chrome_cdp"}.issubset(ids))


if __name__ == "__main__":
    unittest.main()
