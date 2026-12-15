import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from evoagent_lite.interfaces.web import WebApp

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples" / "demo.diff"


class WebConsoleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="evoagent-lite-web-")
        self.app = WebApp(
            db_path=Path(self.tmp.name) / "web.db",
            demo_diff=DEMO,
        )
        self.server = self.app.make_server("127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def request(self, path, payload=None):
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_console_review_pause_resume_history_and_html(self):
        with urllib.request.urlopen(self.base + "/") as response:
            html = response.read().decode("utf-8")
        self.assertIn("EvoAgent-Lite", html)
        self.assertIn("/api/review", html)

        status, health = self.request("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])
        self.assertIn("deepseek", health["models"])

        status, demo = self.request("/api/demo")
        self.assertEqual(status, 200)
        self.assertEqual(demo["filename"], "demo.diff")
        self.assertIn("app.py", demo["diff"])

        status, paused = self.request(
            "/api/review",
            {
                "diff": demo["diff"],
                "model": "rule",
                "budget": 3,
                "tenant": "web",
                "repo": "local",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(paused["status"], "paused_budget")
        self.assertEqual(paused["used"], 3)
        self.assertEqual(paused["budget"], 3)
        self.assertIsNone(paused["report"])
        run_id = paused["run_id"]

        status, runs = self.request("/api/runs?limit=5")
        self.assertEqual(status, 200)
        self.assertIn(run_id, [run["id"] for run in runs["runs"]])

        status, resumed = self.request(
            "/api/resume",
            {"run_id": run_id, "extra_budget": 20},
        )
        self.assertEqual(status, 200)
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["used"], 8)
        self.assertEqual(resumed["report"]["summary"]["total"], 4)
        self.assertEqual(resumed["report"]["summary"]["high"], 2)

        status, detail = self.request(f"/api/run/{run_id}")
        self.assertEqual(status, 200)
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(detail["report"]["summary"]["total"], 4)

        status, error = self.request(
            "/api/review",
            {"diff": "", "model": "rule", "budget": 10},
        )
        self.assertEqual(status, 400)
        self.assertIn("diff is empty", error["error"])

    def test_deepseek_without_key_is_reported_clearly(self):
        with patch.dict(
            os.environ,
            {"DEEPSEEK_API_KEY": "", "OPENAI_API_KEY": ""},
        ):
            status, error = self.request(
                "/api/review",
                {
                    "diff": DEMO.read_text(encoding="utf-8"),
                    "model": "deepseek",
                    "budget": 100,
                },
            )
        self.assertEqual(status, 400)
        self.assertIn("DEEPSEEK_API_KEY", error["error"])


if __name__ == "__main__":
    unittest.main()
