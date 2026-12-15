import shutil
import tempfile
import unittest
from pathlib import Path

from evoagent_lite.domain.findings import Finding
from evoagent_lite.infrastructure.sqlite_store import Store
from evoagent_lite.review.gates import FindingGate
from evoagent_lite.review.pipeline import ReviewPipeline
from evoagent_lite.runtime import BudgetPaused, RepoVersionConflict, RunConflict

ROOT = Path(__file__).resolve().parents[1]
DIFF = (ROOT / "examples" / "demo.diff").read_text(encoding="utf-8")
EXPECTED_RULES = {"SEC001", "SEC002", "COR001", "COR002"}


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="evoagent-lite-test-")
        self.db = str(Path(self.tmp) / "runs.db")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _pipeline(self, fault_hook=None, memory=False):
        return ReviewPipeline(Store(self.db), memory=memory, fault_hook=fault_hook)

    def test_budget_pause_then_resume_does_not_repeat_completed_work(self):
        paused = self._pipeline()
        with self.assertRaises(BudgetPaused) as context:
            paused.run(DIFF, budget=3, run_id="paused-run")
        self.assertEqual(context.exception.used, 3)
        store = Store(self.db)
        self.assertEqual(store.get_run("paused-run")["status"], "paused_budget")

        report = paused.resume("paused-run", extra_budget=20)
        self.assertEqual({f["rule"] for f in report["findings"]}, EXPECTED_RULES)
        self.assertEqual(store.get_run("paused-run")["status"], "completed")
        self.assertEqual(store.get_run("paused-run")["used"], 8)

        normal = self._pipeline().run(DIFF, budget=50, run_id="normal-run")
        self.assertEqual(Store(self.db).get_run("normal-run")["used"], 8)
        self.assertEqual(normal["findings"], report["findings"])

    def test_node_checkpoint_survives_a_crash_after_plan(self):
        crashed = {"fired": False}

        def fault_hook(kind, name):
            if kind == "node" and name == "plan" and not crashed["fired"]:
                crashed["fired"] = True
                raise RuntimeError("simulated crash after plan")

        with self.assertRaises(RuntimeError):
            self._pipeline(fault_hook=fault_hook).run(DIFF, budget=50, run_id="fault-run")
        store = Store(self.db)
        self.assertEqual(store.get_node("fault-run", "plan")["status"], "done")
        self.assertEqual(store.get_run("fault-run")["used"], 1)

        report = self._pipeline().resume("fault-run")
        self.assertEqual({f["rule"] for f in report["findings"]}, EXPECTED_RULES)
        self.assertEqual(store.get_run("fault-run")["used"], 8)

    def test_worker_session_checkpoint_survives_a_crash_after_a_tool(self):
        crashed = {"fired": False}

        def fault_hook(kind, name):
            if kind == "session" and name == "batch-001:security" and not crashed["fired"]:
                crashed["fired"] = True
                raise RuntimeError("simulated crash after scan")

        with self.assertRaises(RuntimeError):
            self._pipeline(fault_hook=fault_hook).run(DIFF, budget=50, run_id="session-run")
        store = Store(self.db)
        session = store.get_session("session-run", "batch-001:security")
        self.assertIsNotNone(session)
        self.assertEqual(session["steps"], 1)
        self.assertEqual(len(session["history"]), 2)
        self.assertTrue(session["history"][1].get("ref"))
        self.assertTrue(session["history"][1].get("digest"))
        self.assertNotIn("result", session["history"][1])
        self.assertIsNotNone(
            store.get_tool_result("session-run", "batch-001:security", 0)
        )
        # Lead plan (1) + correctness worker (3) + security worker's first scan (1)
        self.assertEqual(store.get_run("session-run")["used"], 5)

        report = self._pipeline().resume("session-run")
        self.assertEqual({f["rule"] for f in report["findings"]}, EXPECTED_RULES)
        self.assertEqual(store.get_run("session-run")["used"], 8)
        final_session = store.get_session("session-run", "batch-001:security")
        self.assertTrue(final_session["done"])
        self.assertEqual(final_session["steps"], 3)

    def test_resume_rejects_a_changed_repository_version(self):
        repo = Path(self.tmp) / "repo"
        repo.mkdir()
        for name in ("app.py", "auth.py", "helpers.py"):
            (repo / name).write_text("# initial\n", encoding="utf-8")
        pipeline = self._pipeline()
        with self.assertRaises(BudgetPaused):
            pipeline.run(DIFF, budget=3, run_id="repo-run", repo_root=str(repo))
        (repo / "app.py").write_text("# modified\n", encoding="utf-8")
        with self.assertRaises(RepoVersionConflict):
            self._pipeline().resume("repo-run", extra_budget=20)

    def test_duplicate_run_id_is_rejected(self):
        pipeline = self._pipeline()
        pipeline.run(DIFF, budget=50, run_id="same")
        with self.assertRaises(RunConflict):
            pipeline.run(DIFF, budget=50, run_id="same")

    def test_findings_are_written_to_tenant_scoped_memory(self):
        pipeline = self._pipeline(memory=True)
        pipeline.run(DIFF, budget=50, tenant="tenant-a", repo="repo-a", run_id="mem-run")
        memories = Store(self.db).list_memories("tenant-a", "repo-a")
        self.assertEqual(len(memories), 4)
        self.assertEqual(Store(self.db).list_memories("tenant-b", "repo-a"), [])


class GateTests(unittest.TestCase):
    def test_quote_with_double_quotes_matches_observation(self):
        quote = '    API_KEY = "sk-demo-12345"'
        observations = {
            "security": [
                {
                    "index": 0,
                    "tool": "scan_patterns",
                    "args": {"domain": "security"},
                    "result": {"hits": [{"quote": quote}]},
                }
            ]
        }
        candidate = {
            "rule": "SEC002",
            "path": "app.py",
            "line": 3,
            "severity": "high",
            "message": "Hardcoded credential",
            "confidence": 0.88,
            "evidence": {"observation": 0, "tool": "scan_patterns", "quote": quote},
            "_source": "security",
        }
        result = FindingGate().apply(
            [candidate], {"app.py": {3: quote}}, observations
        )
        self.assertEqual(len(result["findings"]), 1)
        self.assertEqual(result["findings"][0]["source"], "security")
        self.assertEqual(result["rejected"], [])

    def test_missing_evidence_is_rejected(self):
        candidate = {
            "rule": "SEC001",
            "path": "app.py",
            "line": 4,
            "severity": "high",
            "message": "Dynamic code execution",
            "confidence": 0.9,
            "evidence": {"observation": 0, "tool": "scan_patterns", "quote": "not in the scan"},
            "_source": "security",
        }
        observations = {
            "security": [
                {
                    "index": 0,
                    "tool": "scan_patterns",
                    "args": {},
                    "result": {"hits": [{"quote": "return eval(input())"}]},
                }
            ]
        }
        result = FindingGate().apply(
            [candidate], {"app.py": {4: "    return eval(input())"}}, observations
        )
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["rejected"][0]["reason"], "evidence quote not found in observation")

    def test_duplicate_finding_keeps_higher_confidence(self):
        quote = "    return eval(input())"
        observations = {
            "security": [
                {
                    "index": 0,
                    "tool": "scan_patterns",
                    "args": {},
                    "result": {"hits": [{"quote": quote}]},
                }
            ]
        }

        def candidate(confidence):
            return {
                "rule": "SEC001",
                "path": "app.py",
                "line": 4,
                "severity": "high",
                "message": "Dynamic code execution",
                "confidence": confidence,
                "evidence": {"observation": 0, "tool": "scan_patterns", "quote": quote},
                "_source": "security",
            }

        result = FindingGate().apply(
            [candidate(0.7), candidate(0.95)],
            {"app.py": {4: quote}},
            observations,
        )
        self.assertEqual(len(result["findings"]), 1)
        self.assertEqual(result["findings"][0]["confidence"], 0.95)


if __name__ == "__main__":
    unittest.main()
