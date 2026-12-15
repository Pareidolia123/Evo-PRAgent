import json
import tempfile
import unittest
from pathlib import Path

from evoagent_lite.agents.strategy import ensure_default_artifacts
from evoagent_lite.domain.rules import DEFAULT_POLICY
from evoagent_lite.evolution import (
    ArtifactEvolutionEngine,
    EvolutionEngine,
    ProposalGenerator,
    evaluate_policy,
    holdout_cases,
    validation_cases,
)
from evoagent_lite.infrastructure.sqlite_store import Store
from evoagent_lite.review.memory import MemoryManager
from evoagent_lite.review.pipeline import ReviewConfig, ReviewPipeline


class EvolutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(prefix="evoagent-lite-evo-", suffix=".db", delete=False)
        self.db = self.tmp.name
        self.tmp.close()
        self.store = Store(self.db)
        self.engine = EvolutionEngine(self.store)
        self.validation = validation_cases()
        self.holdout = holdout_cases()

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(self.db + suffix).unlink()
            except FileNotFoundError:
                pass

    def test_baseline_validation_scores(self):
        baseline = evaluate_policy(DEFAULT_POLICY, self.validation)
        self.assertEqual((baseline["tp"], baseline["fp"], baseline["fn"]), (7, 0, 2))
        self.assertAlmostEqual(baseline["f1"], 0.875, places=6)
        holdout = evaluate_policy(DEFAULT_POLICY, self.holdout)
        self.assertEqual((holdout["tp"], holdout["fp"], holdout["fn"]), (3, 0, 2))
        self.assertAlmostEqual(holdout["f1"], 0.75, places=6)

    def test_validation_only_candidate_is_rejected_by_holdout(self):
        baseline = self.engine.ensure_baseline()
        self.assertEqual(baseline["version"], 1)
        candidate = self.engine.propose_from_validation(self.validation)
        self.assertIsNotNone(candidate)
        self.assertEqual(
            candidate["body"]["rules"],
            sorted(DEFAULT_POLICY["rules"] + ["SEC003", "COR003"]),
        )
        result = self.engine.evaluate(candidate["id"], self.validation, self.holdout)
        evidence = result["evidence"]
        self.assertEqual(evidence["validation"]["baseline"]["f1"], 0.875)
        self.assertEqual(evidence["validation"]["candidate"]["f1"], 0.947368)
        self.assertTrue(evidence["validation"]["passed"])
        self.assertTrue(evidence["holdout"]["executed"])
        self.assertEqual(evidence["holdout"]["candidate"]["f1"], 0.714286)
        self.assertFalse(evidence["holdout"]["passed"])
        self.assertEqual(result["version"]["status"], "rejected")
        with self.assertRaises(ValueError):
            self.engine.release(candidate["id"])

    def test_narrow_candidate_passes_both_and_can_roll_back(self):
        self.engine.ensure_baseline()
        candidate = self.engine.propose(add_rules=["SEC003"], reason="narrow test")
        result = self.engine.evaluate(candidate["id"], self.validation, self.holdout)
        evidence = result["evidence"]
        self.assertTrue(evidence["validation"]["passed"])
        self.assertTrue(evidence["holdout"]["passed"])
        self.assertEqual(evidence["holdout"]["candidate"]["f1"], 1.0)
        self.assertEqual(result["version"]["status"], "validated")
        released = self.engine.release(candidate["id"])
        self.assertEqual(released["status"], "active")
        self.assertEqual(self.engine.active()["version"], candidate["version"])
        restored = self.engine.rollback()
        self.assertEqual(restored["version"], 1)
        self.assertEqual(self.engine.active()["version"], 1)

    def test_failed_validation_does_not_open_holdout(self):
        self.engine.ensure_baseline()
        candidate = self.engine.propose(min_confidence=0.85, reason="aggressive threshold")
        result = self.engine.evaluate(candidate["id"], self.validation, self.holdout)
        evidence = result["evidence"]
        self.assertFalse(evidence["validation"]["passed"])
        self.assertFalse(evidence["holdout"]["executed"])
        self.assertIsNone(evidence["holdout"]["candidate"])
        self.assertEqual(result["version"]["status"], "rejected")

    def test_review_uses_active_policy_version(self):
        self.engine.ensure_baseline()
        candidate = self.engine.propose(add_rules=["SEC003"], reason="add SQL rule")
        self.engine.evaluate(candidate["id"], self.validation, self.holdout)
        self.engine.release(candidate["id"])
        store = Store(self.db)
        pipeline = ReviewPipeline(store, memory=False)
        diff = (
            "diff --git a/db.py b/db.py\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/db.py\n"
            "@@ -0,0 +1,2 @@\n"
            "+def q(cursor, uid):\n"
            "+    cursor.execute(f\"SELECT * FROM t WHERE id = {uid}\")\n"
        )
        report = pipeline.run(diff, budget=30, run_id="policy-run")
        self.assertEqual([finding["rule"] for finding in report["findings"]], ["SEC003"])
        self.assertEqual(report["policy"]["version"], candidate["version"])


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(prefix="evoagent-lite-mem-", suffix=".db", delete=False)
        self.db = self.tmp.name
        self.tmp.close()
        self.store = Store(self.db)
        self.memory = MemoryManager(self.store)

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(self.db + suffix).unlink()
            except FileNotFoundError:
                pass

    def test_memory_is_scoped_by_tenant_and_repository(self):
        finding = {"rule": "SEC001", "path": "app.py", "line": 4, "severity": "high"}
        self.memory.remember_finding("tenant-a", "repo-a", finding, run_id="r1")
        self.assertEqual(len(self.memory.recall("tenant-a", "repo-a", "app.py security")), 1)
        self.assertEqual(self.memory.recall("tenant-b", "repo-a", "app.py security"), [])
        self.assertEqual(self.memory.recall("tenant-a", "repo-b", "app.py security"), [])

    def test_feedback_is_aggregated_per_rule(self):
        self.memory.remember_feedback("t", "r", "SEC001", accepted=True)
        self.memory.remember_feedback("t", "r", "SEC001", accepted=False)
        rows = self.memory.recall("t", "r", "feedback SEC001", scopes=("procedural",))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], {"accepted": 1, "rejected": 1})


class ArtifactEvolutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(prefix="evoagent-lite-art-", suffix=".db", delete=False)
        self.db = self.tmp.name
        self.tmp.close()
        self.store = Store(self.db)
        ensure_default_artifacts(self.store)
        self.engine = ArtifactEvolutionEngine(self.store)
        self.validation = validation_cases()
        self.holdout = holdout_cases()

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(self.db + suffix).unlink()
            except FileNotFoundError:
                pass

    def test_bad_fix_becomes_verification_skill_and_passes_gate(self):
        proposals = ProposalGenerator(self.engine)
        v12 = next(case for case in self.validation if case.id.startswith("v12-"))
        candidate = proposals.from_case(v12, DEFAULT_POLICY)
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["kind"], "skill")
        body = candidate["body"]
        self.assertTrue(body["require_verification"])
        self.assertEqual([step["step"] for step in body["verification_steps"]], ["compile:python", "rescan:enabled"])
        result = self.engine.evaluate(candidate["id"], self.validation, self.holdout)
        self.assertTrue(result["evidence"]["validation"]["passed"])
        self.assertTrue(result["evidence"]["holdout"]["passed"])
        self.assertEqual(result["version"]["status"], "validated")
        released = self.engine.release(candidate["id"])
        self.assertEqual(released["version"], 2)
        restored = self.engine.rollback("skill", "core-review")
        self.assertEqual(restored["version"], 1)

    def test_prompt_candidate_is_rejected_when_it_does_not_help(self):
        proposals = ProposalGenerator(self.engine)
        v11 = next(case for case in self.validation if case.id.startswith("v11-"))
        trigger_policy = {
            "rules": sorted(set(DEFAULT_POLICY["rules"]) | {"COR003"}),
            "min_confidence": 0.55,
        }
        candidate = proposals.from_case(v11, trigger_policy)
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["body"]["suppress_rules"], ["COR003"])
        result = self.engine.evaluate(candidate["id"], self.validation, self.holdout)
        self.assertEqual(result["evidence"]["decision"], "rejected")
        with self.assertRaises(ValueError):
            self.engine.release(candidate["id"])


if __name__ == "__main__":
    unittest.main()
