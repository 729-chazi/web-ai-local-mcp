"""从超大 server.py 拆解出的高内聚服务端辅助子包。"""

from mcp_server.code_mode import (
    is_code_mode_available,
    run_readonly_script,
    shutdown_code_mode_pool,
)
from mcp_server.context_pack import build_context_pack
from mcp_server.diagnostics import (
    format_diagnostics_report,
    run_check_diagnostics,
    shutdown_diagnostics_pool,
)
from mcp_server.doctor import run_environment_doctor
from mcp_server.file_utils import (
    _MAX_SHA256_READ_BYTES,
    _SHA256_HEX_RE,
    _atomic_write_bytes,
    _atomic_write_text,
    _compute_file_sha256_prefix,
    _find_symlink_in_path,
    _human_size,
    _is_binary_bytes,
    _normalize_expected_sha256,
    _verify_expected_sha256,
)
from mcp_server.read_cache import (
    check_duplicate_read,
    invalidate_read_cache,
    record_read_cache,
    reset_read_cache,
)
from mcp_server.session_budget import (
    auto_save_compact_handoff,
    get_any_handoff_recommendation,
    get_latest_active_gate_sid,
    record_session_tool_output,
    reset_session_budget,
)
from mcp_server.work_gate_tool import execute_work_gate

__all__ = [
    "_MAX_SHA256_READ_BYTES",
    "_SHA256_HEX_RE",
    "_atomic_write_bytes",
    "_atomic_write_text",
    "_compute_file_sha256_prefix",
    "_find_symlink_in_path",
    "_human_size",
    "_is_binary_bytes",
    "_normalize_expected_sha256",
    "_verify_expected_sha256",
    "auto_save_compact_handoff",
    "build_context_pack",
    "check_duplicate_read",
    "execute_work_gate",
    "format_diagnostics_report",
    "get_any_handoff_recommendation",
    "get_latest_active_gate_sid",
    "invalidate_read_cache",
    "is_code_mode_available",
    "record_read_cache",
    "record_session_tool_output",
    "reset_read_cache",
    "reset_session_budget",
    "run_check_diagnostics",
    "run_environment_doctor",
    "run_readonly_script",
    "shutdown_code_mode_pool",
    "shutdown_diagnostics_pool",
]
