import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from evoagent_lite.interfaces.cli import main

ROOT = Path(__file__).resolve().parents[1]
DEMO = str(ROOT / "examples" / "demo.diff")


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="evoagent-lite-cli-")
        self.db = str(Path(self.tmp.name) / "cli.db")

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_review_pause_resume_and_report(self):
        code, _, err = self._run(
            ["review", "--diff", DEMO, "--db", self.db, "--budget", "3", "--run-id", "cli-run"]
        )
        self.assertEqual(code, 2)
        self.assertIn("budget paused", err)
        code, out, _ = self._run(
            ["resume", "cli-run", "--db", self.db, "--extra-budget", "20", "--json"]
        )
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual(report["summary"]["total"], 4)
        code, out, _ = self._run(["report", "cli-run", "--db", self.db, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["summary"]["total"], 4)
        code, out, _ = self._run(["runs", "--db", self.db])
        self.assertEqual(code, 0)
        self.assertIn("completed", out)

    def test_evolve_and_demo_commands(self):
        code, out, _ = self._run(["evolve"])
        self.assertEqual(code, 0)
        self.assertIn("decision=rejected", out)
        self.assertIn("decision=validated", out)
        self.assertIn("rolled back", out)

        code, out, _ = self._run(["demo"])
        self.assertEqual(code, 0)
        self.assertIn("paused at run demo-run", out)
        self.assertIn("resumed and completed", out)
        self.assertIn("Findings: 4", out)


if __name__ == "__main__":
    unittest.main()
