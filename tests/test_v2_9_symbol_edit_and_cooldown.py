"""Unit tests for symbol-scoped edit_file(symbol=...) and TTL persistent SoftCooldownStore (Batch 6)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import unittest

from mcp_server.soft_cooldown import SoftCooldownStore
import server


SAMPLE_PY = """\
class Alpha:
    def run(self):
        value = 1
        return value


class Beta:
    def run(self):
        value = 1
        return value


def helper_alpha():
    return "old"
"""


class TestSymbolScopedEditFile(unittest.TestCase):
    def test_scoped_edit_only_modifies_target_symbol(self):
        with tempfile.TemporaryDirectory(prefix="sym-edit-") as td:
            fp = Path(td) / "demo.py"
            fp.write_text(SAMPLE_PY, encoding="utf-8")
            asyncio.run(server.read_file(path=str(fp)))

            res = asyncio.run(
                server.edit_file(
                    path=str(fp),
                    symbol="Beta.run",
                    old_text="value = 1",
                    new_text="value = 42",
                )
            )
            self.assertIn("已修改文件", res)
            updated = fp.read_text(encoding="utf-8")
            self.assertIn("class Alpha:\n    def run(self):\n        value = 1", updated)
            self.assertIn("class Beta:\n    def run(self):\n        value = 42", updated)

    def test_whole_symbol_replacement_when_old_text_empty(self):
        with tempfile.TemporaryDirectory(prefix="sym-replace-") as td:
            fp = Path(td) / "demo.py"
            fp.write_text(SAMPLE_PY, encoding="utf-8")
            asyncio.run(server.read_file(path=str(fp)))

            res = asyncio.run(
                server.edit_file(
                    path=str(fp),
                    symbol="helper_alpha",
                    old_text="",
                    new_text='def helper_alpha():\n    return "new"',
                )
            )
            self.assertIn("已修改文件", res)
            updated = fp.read_text(encoding="utf-8")
            self.assertIn('return "new"', updated)
            self.assertNotIn('return "old"', updated)

    def test_ambiguous_or_substring_symbol_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="sym-fail-") as td:
            fp = Path(td) / "demo.py"
            fp.write_text(SAMPLE_PY, encoding="utf-8")
            asyncio.run(server.read_file(path=str(fp)))

            # Duplicate bare method name `run` in Alpha and Beta -> MUST fail-closed
            res_dup = asyncio.run(
                server.edit_file(
                    path=str(fp),
                    symbol="run",
                    old_text="value = 1",
                    new_text="value = 99",
                )
            )
            self.assertIn("找到 2 个匹配", res_dup)
            self.assertEqual(fp.read_text(encoding="utf-8"), SAMPLE_PY)

            # Substring `helper` must NOT fuzzy-match `helper_alpha` in strict edit mode
            res_sub = asyncio.run(
                server.edit_file(
                    path=str(fp),
                    symbol="helper",
                    old_text="old",
                    new_text="new",
                )
            )
            self.assertIn("未找到符号", res_sub)
            self.assertEqual(fp.read_text(encoding="utf-8"), SAMPLE_PY)

    def test_batch_symbol_edits_apply_atomically(self):
        with tempfile.TemporaryDirectory(prefix="sym-batch-") as td:
            fp = Path(td) / "demo.py"
            fp.write_text(SAMPLE_PY, encoding="utf-8")
            asyncio.run(server.read_file(path=str(fp)))

            res = asyncio.run(
                server.edit_file(
                    path=str(fp),
                    edits=[
                        {"symbol": "Alpha.run", "old_text": "value = 1", "new_text": "value = 10"},
                        {"symbol": "helper_alpha", "new_text": 'def helper_alpha():\n    return "batch"'},
                    ],
                )
            )
            self.assertIn("批量原子修改完成", res)
            updated = fp.read_text(encoding="utf-8")
            self.assertIn("value = 10", updated)
            self.assertIn("value = 1", updated)  # Beta.run untouched
            self.assertIn('return "batch"', updated)


class TestSoftCooldownPersistence(unittest.TestCase):
    def test_persists_active_cooldown_across_restart_and_drops_expired(self):
        with tempfile.TemporaryDirectory(prefix="cooldown-persist-") as td:
            state_file = Path(td) / "soft_cooldown.json"
            mono = [1000.0]
            wall = [1_700_000_000.0]

            store1 = SoftCooldownStore(
                default_ttl_s=600.0,
                clock=lambda: mono[0],
                wall_clock=lambda: wall[0],
                state_path=state_file,
            )
            store1.record_failure("gemini-web", "acct_a", threshold=2, ttl_s=600.0)
            self.assertFalse(store1.is_cooled_down("gemini-web", "acct_a"))
            store1.record_failure("gemini-web", "acct_a", threshold=2, ttl_s=600.0)
            self.assertTrue(store1.is_cooled_down("gemini-web", "acct_a"))
            self.assertTrue(state_file.is_file())

            # Simulate hot-restart 120s later with a brand-new monotonic clock origin
            mono2 = [50.0]
            wall2 = [wall[0] + 120.0]
            store2 = SoftCooldownStore(
                default_ttl_s=600.0,
                clock=lambda: mono2[0],
                wall_clock=lambda: wall2[0],
                state_path=state_file,
            )
            self.assertTrue(store2.is_cooled_down("gemini-web", "acct_a"))

            # Advance past remaining 480s -> expires cleanly
            mono2[0] += 481.0
            self.assertFalse(store2.is_cooled_down("gemini-web", "acct_a"))

            # Restart after full TTL -> expired record dropped on load
            store3 = SoftCooldownStore(
                default_ttl_s=600.0,
                clock=lambda: 10.0,
                wall_clock=lambda: wall[0] + 700.0,
                state_path=state_file,
            )
            self.assertEqual(store3.entries, {})

    def test_corrupt_state_file_is_ignored_safely(self):
        with tempfile.TemporaryDirectory(prefix="cooldown-corrupt-") as td:
            state_file = Path(td) / "soft_cooldown.json"
            state_file.write_text("{corrupt-json", encoding="utf-8")
            store = SoftCooldownStore(state_path=state_file)
            self.assertEqual(store.entries, {})
            store.record_failure("aistudio", "acct_b", threshold=1, ttl_s=60.0)
            self.assertTrue(store.is_cooled_down("aistudio", "acct_b"))


if __name__ == "__main__":
    unittest.main()
