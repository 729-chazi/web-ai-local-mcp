"""Unit tests for MCP_TOOLSETS filtering and fail-closed MCP_READONLY mode (Batch 3)."""

from __future__ import annotations

import unittest

from mcp.server.mcpserver import MCPServer

from mcp_server.toolsets import (
    ALL_KNOWN_TOOLS,
    OPTIONAL_TOOLS,
    READONLY_TOOLS,
    apply_toolset_filter,
    resolve_enabled_tools,
)


class TestMcpToolsets(unittest.TestCase):
    def test_all_registered_server_tools_are_mapped(self):
        import server

        registered = {t.name for t in server.mcp._tool_manager.list_tools()}
        self.assertTrue(
            registered.issubset(ALL_KNOWN_TOOLS),
            msg=f"Unmapped registered tools: {registered - ALL_KNOWN_TOOLS}",
        )
        self.assertEqual(
            registered | OPTIONAL_TOOLS,
            set(ALL_KNOWN_TOOLS),
            msg=f"Toolset registry drift: missing={ALL_KNOWN_TOOLS - (registered | OPTIONAL_TOOLS)}",
        )
        for opt in OPTIONAL_TOOLS:
            self.assertNotIn(opt, READONLY_TOOLS)

    def test_default_keeps_all_tools(self):
        enabled, ro, spec = resolve_enabled_tools("", readonly=False)
        self.assertFalse(ro)
        self.assertEqual(spec, "all")
        self.assertEqual(enabled, set(ALL_KNOWN_TOOLS))

    def test_unknown_or_typoed_toolsets_fail_closed(self):
        for bad in ("radonly", "unknown_group", "foo,bar", "all,typo"):
            enabled, ro, spec = resolve_enabled_tools(bad, readonly=False)
            self.assertFalse(ro)
            self.assertEqual(enabled, set(), msg=f"Expected fail-closed empty set for {bad!r}")
            self.assertEqual(spec, "none")

        srv = MCPServer("test-fail-closed")

        @srv.tool()
        def read_file() -> str:
            return "ok"

        @srv.tool()
        def run_command() -> str:
            return "ok"

        summary = apply_toolset_filter(srv, raw_toolsets="radonly", readonly=False)
        self.assertEqual(summary["enabled"], [])
        self.assertEqual(set(summary["removed"]), {"read_file", "run_command"})
        self.assertEqual(summary["unknown"], ["radonly"])
        self.assertEqual({t.name for t in srv._tool_manager.list_tools()}, set())

    def test_case_whitespace_and_duplicate_normalization(self):
        enabled, ro, spec = resolve_enabled_tools(" Core , web , CORE , ", readonly=False)
        self.assertFalse(ro)
        self.assertEqual(spec, "core,web")
        self.assertIn("read_file", enabled)
        self.assertIn("edit_file", enabled)
        self.assertIn("capture_web_page", enabled)
        self.assertNotIn("capture_simulator", enabled)

    def test_readonly_mode_physically_excludes_all_mutating_and_exec_tools(self):
        for raw, ro in (("readonly", False), ("", True), ("all", True), ("core,admin,web,collab", True)):
            enabled, is_ro, _ = resolve_enabled_tools(raw, readonly=ro)
            if ro:
                self.assertTrue(is_ro)
            self.assertEqual(enabled, set(READONLY_TOOLS))
            for forbidden in (
                "write_file",
                "edit_file",
                "run_command",
                "run_admin_command",
                "background_job",
                "work_gate",
                "project_memory",
                "handoff",
                "report_task_done",
                "worktree_manage",
                "swarm",
            ):
                self.assertNotIn(forbidden, enabled)

    def test_composable_groups_union_precisely(self):
        enabled, ro, spec = resolve_enabled_tools("core,web", readonly=False)
        self.assertFalse(ro)
        self.assertEqual(spec, "core,web")
        self.assertIn("read_file", enabled)
        self.assertIn("edit_file", enabled)
        self.assertIn("capture_web_page", enabled)
        self.assertIn("ask_local_ai", enabled)
        self.assertNotIn("capture_simulator", enabled)
        self.assertNotIn("run_admin_command", enabled)
        self.assertNotIn("get_pending_task", enabled)
        self.assertNotIn("worktree_manage", enabled)
        self.assertNotIn("swarm", enabled)

        collab_enabled, _, collab_spec = resolve_enabled_tools("collab", readonly=False)
        self.assertEqual(collab_spec, "collab")
        self.assertEqual(collab_enabled, {"worktree_manage", "swarm"})

    def test_apply_toolset_filter_removes_tools_from_real_mcp_server(self):
        srv = MCPServer("test-toolsets")

        @srv.tool()
        def read_file() -> str:
            return "ok"

        @srv.tool()
        def write_file() -> str:
            return "ok"

        @srv.tool()
        def run_command() -> str:
            return "ok"

        @srv.tool()
        def worktree_manage() -> str:
            return "ok"

        @srv.tool()
        def swarm() -> str:
            return "ok"

        @srv.tool()
        def capture_simulator() -> str:
            return "ok"

        summary = apply_toolset_filter(srv, raw_toolsets="readonly", readonly=True)
        remaining = {t.name for t in srv._tool_manager.list_tools()}
        self.assertEqual(remaining, {"read_file"})
        self.assertEqual(
            set(summary["removed"]),
            {"write_file", "run_command", "worktree_manage", "swarm", "capture_simulator"},
        )
        self.assertTrue(summary["readonly"])

    def test_unsupported_server_fails_closed_when_filtering_requested(self):
        class DummyServer:
            pass

        with self.assertRaises(RuntimeError):
            apply_toolset_filter(DummyServer(), raw_toolsets="", readonly=True)
        with self.assertRaises(RuntimeError):
            apply_toolset_filter(DummyServer(), raw_toolsets="core", readonly=False)

        noop = apply_toolset_filter(DummyServer(), raw_toolsets="", readonly=False)
        self.assertEqual(noop["spec"], "unsupported")


if __name__ == "__main__":
    unittest.main()
