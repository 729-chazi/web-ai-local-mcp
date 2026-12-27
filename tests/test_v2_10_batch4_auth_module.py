"""Unit tests for v2.10 Batch 4: mcp_server.auth extraction & server.py re-export compatibility."""

from __future__ import annotations

import logging
from pathlib import Path
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mcp_server import auth as mcp_auth
from mcp_server.runtime_sync import discover_sync_files, is_allowed_sync_relpath
import server


class TestBatch4AuthModularization(unittest.TestCase):
    def test_server_reexports_identical_auth_symbols(self) -> None:
        for name in (
            "_LAN_ALLOWED_PATHS",
            "_SECRET_PATH_LOG_RE",
            "_RedactSecretPathFilter",
            "_PROXY_HEADER_NAMES",
            "_MAX_HTTP_BODY_BYTES",
            "_BodyTooLargeError",
            "_send_plain_response",
            "_READONLY_ALLOWED_RPC_METHODS",
            "_LanReadOnlyGateMiddleware",
        ):
            self.assertIs(getattr(server, name), getattr(mcp_auth, name), f"re-export mismatch: {name}")

    def test_redact_secret_path_filter_masks_args_and_msg(self) -> None:
        filt = mcp_auth._RedactSecretPathFilter()
        rec_args = logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg='%s - "%s %s HTTP/1.1" %s',
            args=("127.0.0.1", "POST", "/mcp/SuperSecretToken999", 200),
            exc_info=None,
        )
        self.assertTrue(filt.filter(rec_args))
        self.assertNotIn("SuperSecretToken999", str(rec_args.args))
        self.assertIn("/mcp/", str(rec_args.args))

        rec_msg = logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg="GET /m/MobileSecret12345 HTTP/1.1",
            args=(),
            exc_info=None,
        )
        self.assertTrue(filt.filter(rec_msg))
        self.assertNotIn("MobileSecret12345", rec_msg.msg)
        self.assertIn("/m/", rec_msg.msg)

    def test_runtime_sync_discovers_auth_module(self) -> None:
        self.assertTrue(is_allowed_sync_relpath("mcp_server/auth.py"))
        discovered = discover_sync_files(REPO_ROOT)
        self.assertIn("mcp_server/auth.py", discovered)


if __name__ == "__main__":
    unittest.main()
