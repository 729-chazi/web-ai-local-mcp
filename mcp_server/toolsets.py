"""Composable MCP toolset filtering and fail-closed read-only mode (MCP_TOOLSETS / MCP_READONLY)."""

from __future__ import annotations

import os
from typing import Any

READONLY_TOOLS: frozenset[str] = frozenset(
    {
        "list_files",
        "read_file",
        "read_image",
        "search_files",
        "inspect_project",
        "codegraph_explore",
        "check_diagnostics",
        "build_context_pack",
        "run_readonly_script",
        "skills",
    }
)

TOOLSET_GROUPS: dict[str, frozenset[str]] = {
    "readonly": READONLY_TOOLS,
    "core": READONLY_TOOLS
    | frozenset(
        {
            "write_file",
            "edit_file",
            "run_command",
            "background_job",
            "project_memory",
            "work_gate",
            "handoff",
        }
    ),
    "web": frozenset({"capture_web_page", "ask_local_ai"}),
    "ios": frozenset({"capture_simulator"}),
    "delegate": frozenset({"get_pending_task", "report_task_done"}),
    "collab": frozenset({"worktree_manage", "swarm"}),
    "admin": frozenset({"run_admin_command"}),
}

OPTIONAL_TOOLS: frozenset[str] = frozenset(
    {"worktree_manage", "swarm", "get_pending_task", "report_task_done", "run_admin_command"}
)
ALL_KNOWN_TOOLS: frozenset[str] = frozenset().union(*TOOLSET_GROUPS.values())


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _parse_toolset_spec(spec: str) -> tuple[list[str], list[str], bool]:
    """Normalize comma-separated toolset tokens into (valid_tokens, unknown_tokens, has_all)."""
    raw_tokens = [t.strip().lower() for t in spec.split(",") if t.strip()]
    if not raw_tokens:
        return [], [], True

    valid: list[str] = []
    unknown: list[str] = []
    seen_valid: set[str] = set()
    seen_unknown: set[str] = set()
    has_all = False

    for tok in raw_tokens:
        if tok == "all":
            has_all = True
            continue
        if tok in TOOLSET_GROUPS:
            if tok not in seen_valid:
                seen_valid.add(tok)
                valid.append(tok)
        else:
            if tok not in seen_unknown:
                seen_unknown.add(tok)
                unknown.append(tok)

    return valid, unknown, has_all


def resolve_enabled_tools(
    raw_toolsets: str | None = None,
    *,
    readonly: bool | None = None,
    registered_tools: set[str] | frozenset[str] | None = None,
) -> tuple[set[str], bool, str]:
    """Compute the allowed tool name set from MCP_TOOLSETS and MCP_READONLY.

    - Empty / unset / 'all' enables all registered tools unless readonly=True.
    - Comma-separated group names (core, web, ios, delegate, collab, admin, readonly) union their tools.
    - Unknown/misspelled specs with no valid groups fail closed (empty set, spec='none').
    - When readonly=True, strictly intersects with READONLY_TOOLS (fail-closed).
    """
    spec = (
        os.environ.get("MCP_TOOLSETS", "")
        if raw_toolsets is None
        else str(raw_toolsets or "")
    ).strip()
    is_readonly = _env_truthy("MCP_READONLY") if readonly is None else bool(readonly)
    universe = set(registered_tools) if registered_tools is not None else set(ALL_KNOWN_TOOLS)

    valid_tokens, unknown_tokens, has_all = _parse_toolset_spec(spec)
    if has_all and not unknown_tokens:
        enabled = set(universe)
        normalized_spec = "all"
    elif valid_tokens:
        matched: set[str] = set()
        for tok in valid_tokens:
            matched.update(TOOLSET_GROUPS[tok])
        enabled = matched & universe
        normalized_spec = ",".join(valid_tokens)
    else:
        # Fail-closed: non-empty spec with no recognized group must never silently fall back to 'all'.
        enabled = set()
        normalized_spec = "none"

    if is_readonly:
        enabled &= READONLY_TOOLS
        if normalized_spec == "all":
            normalized_spec = "readonly"

    return enabled, is_readonly, normalized_spec


def apply_toolset_filter(
    mcp_server: Any,
    *,
    raw_toolsets: str | None = None,
    readonly: bool | None = None,
) -> dict[str, Any]:
    """Physically remove tools not enabled by MCP_TOOLSETS / MCP_READONLY from an MCPServer."""
    spec = (
        os.environ.get("MCP_TOOLSETS", "")
        if raw_toolsets is None
        else str(raw_toolsets or "")
    ).strip()
    is_readonly = _env_truthy("MCP_READONLY") if readonly is None else bool(readonly)
    _, unknown_tokens, has_all = _parse_toolset_spec(spec)
    filter_requested = is_readonly or (bool(spec) and not (has_all and not unknown_tokens))

    tool_mgr = getattr(mcp_server, "_tool_manager", None)
    if tool_mgr is None or not hasattr(tool_mgr, "list_tools") or not hasattr(mcp_server, "remove_tool"):
        if filter_requested:
            raise RuntimeError(
                "MCP_READONLY / MCP_TOOLSETS requested, but MCPServer does not expose tool removal API (fail-closed)"
            )
        return {
            "enabled": [],
            "removed": [],
            "readonly": False,
            "spec": "unsupported",
            "unknown": unknown_tokens,
        }

    registered = {t.name for t in tool_mgr.list_tools()}
    enabled, is_readonly, normalized_spec = resolve_enabled_tools(
        raw_toolsets=spec,
        readonly=is_readonly,
        registered_tools=registered,
    )
    to_remove = sorted(registered - enabled)
    for name in to_remove:
        mcp_server.remove_tool(name)

    return {
        "enabled": sorted(enabled),
        "removed": to_remove,
        "readonly": is_readonly,
        "spec": normalized_spec,
        "unknown": unknown_tokens,
    }
