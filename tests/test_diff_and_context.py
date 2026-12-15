import unittest
from pathlib import Path

from evoagent_lite.context import ContextIndex, ContextManager
from evoagent_lite.domain.diff import added_lines, coverage, parse_diff, split_batches
from evoagent_lite.domain.rules import DEFAULT_POLICY
from evoagent_lite.evolution.replay import new_file_diff
from evoagent_lite.infrastructure.sqlite_store import Store
import tempfile

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples" / "demo.diff"


class DiffTests(unittest.TestCase):
    def test_demo_batches_are_lossless(self):
        files = parse_diff(DEMO.read_text(encoding="utf-8"))
        self.assertEqual([f.path for f in files], ["app.py", "auth.py", "helpers.py"])
        batches = split_batches(files, max_changed_lines=6)
        self.assertEqual(len(batches), 3)
        self.assertTrue(coverage(files, batches))
        self.assertEqual(
            sum(len(added_lines(f)) for f in files),
            sum(len(added_lines(f)) for batch in batches for f in batch.files),
        )
        for batch in batches:
            self.assertLessEqual(batch.changed_lines, 6)

    def test_oversized_hunk_gets_its_own_batch(self):
        files = parse_diff(new_file_diff("big.py", [f"value_{i} = {i}" for i in range(10)]))
        batches = split_batches(files, max_changed_lines=4)
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].changed_lines, 10)
        self.assertTrue(coverage(files, batches))

    def test_added_line_numbers_follow_new_file(self):
        files = parse_diff(DEMO.read_text(encoding="utf-8"))
        app = files[0]
        self.assertEqual(added_lines(app)[0], (1, "import os"))
        self.assertEqual([line for line, _ in added_lines(app)], [1, 2, 3, 4])


class ContextTests(unittest.TestCase):
    def test_high_risk_lines_survive_truncation(self):
        lines = [f"value_{i} = {i}" for i in range(30)]
        lines.insert(20, "    return eval(user_input)")
        files = parse_diff(new_file_diff("many.py", lines))
        batch = split_batches(files, max_changed_lines=200)[0]
        view = ContextManager(max_chars=250, observation_window=2).diff_view(batch, DEFAULT_POLICY)
        self.assertTrue(view["truncated"])
        shown_lines = [row["line"] for row in view["files"][0]["shown"]]
        self.assertIn(21, shown_lines)
        self.assertTrue(view["files"][0]["omitted"])
        self.assertIn("omitted lines", view["text"])

    def test_observation_window_summarises_old_results(self):
        manager = ContextManager(max_chars=1000, observation_window=2)
        observations = [
            {
                "index": index,
                "tool": "scan_patterns",
                "args": {"domain": "security"},
                "result": {
                    "domain": "security",
                    "files_scanned": ["a.py"],
                    "hit_count": 1,
                    "hits": [{"rule": "SEC001", "line": index}],
                },
            }
            for index in range(3)
        ]
        compacted = manager.compact_observations(observations)
        self.assertTrue(compacted[0].get("omitted"))
        self.assertEqual(compacted[0]["summary"]["hit_count"], 1)
        self.assertIn("result", compacted[1])
        self.assertIn("result", compacted[2])

    def test_context_index_keeps_original_diff_line_for_read_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(str(Path(tmp) / "ctx.db"))
            index = ContextIndex(store, "run-1")
            lines = [f"value_{i} = {i}" for i in range(20)]
            lines.insert(18, "    return eval(user_input)")
            files = parse_diff(new_file_diff("many.py", lines))
            batch = split_batches(files, max_changed_lines=200)[0]
            manager = ContextManager(max_chars=250, observation_window=2, index=index)
            view = manager.diff_view(batch, DEFAULT_POLICY)
            pinned = [row for row in view["files"][0]["shown"] if row["risk"] > 0]
            self.assertTrue(pinned)
            ref = pinned[0]["ref"]
            self.assertEqual(ref, "diff:many.py:19")
            entry = index.read(ref)
            self.assertIsNotNone(entry)
            self.assertEqual(entry["content"], "    return eval(user_input)")

    def test_layered_view_pins_high_risk_and_summarizes_early_process(self):
        files = parse_diff(new_file_diff("many.py", ["x = 1", "return eval(user_input)"]))
        batch = split_batches(files, max_changed_lines=200)[0]
        observations = [
            {
                "index": index,
                "tool": "scan_patterns",
                "args": {"domain": "security"},
                "result": {"hit_count": 1, "hits": [{"rule": "SEC001"}]},
            }
            for index in range(4)
        ]
        manager = ContextManager(max_chars=2000, observation_window=2)
        compact = manager.compact_observations(observations, session="s")
        view = manager.layered_view(batch, compact)
        self.assertEqual(len(view["pinned_code"]), 1)
        self.assertEqual(len(view["key_evidence"]), 4)
        self.assertEqual(len(view["early_process_summary"]), 2)
        self.assertTrue(view["early_process_summary"][0].get("omitted"))
        self.assertEqual(view["recent_tool_results"][0]["index"], 2)
        self.assertIn("context_index", view)


if __name__ == "__main__":
    unittest.main()
