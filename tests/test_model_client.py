import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from evoagent_lite.infrastructure import OpenAICompatibleModel, RuleModel, Store
from evoagent_lite.review import ReviewPipeline

ROOT = Path(__file__).resolve().parents[1]
DIFF = (ROOT / "examples" / "demo.diff").read_text(encoding="utf-8")


class MockOpenAIHandler(BaseHTTPRequestHandler):
    """Emulates an OpenAI-compatible endpoint by replaying RuleModel decisions."""

    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        system = body["messages"][0]["content"]
        user = json.loads(body["messages"][1]["content"])
        if "You are the lead" in system:
            role = "lead"
        elif "You are the critic" in system:
            role = "critic"
        else:
            role = "worker"
        action = RuleModel().decide(role, user["context"], user["recent_history"])
        content = "```json\n" + json.dumps(action) + "\n```"
        raw = json.dumps(
            {"choices": [{"message": {"content": content}}]}
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class ModelClientTests(unittest.TestCase):
    def test_openai_compatible_model_runs_the_pipeline(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockOpenAIHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        tmp = tempfile.TemporaryDirectory(prefix="evoagent-lite-model-")
        try:
            model = OpenAICompatibleModel(
                f"http://127.0.0.1:{server.server_address[1]}",
                "mock-model",
                "fake-key",
                timeout=5,
            )
            store = Store(str(Path(tmp.name) / "runs.db"))
            report = ReviewPipeline(store, model=model, memory=False).run(
                DIFF, budget=100, run_id="mock-http"
            )
            self.assertEqual(report["model"], "openai:mock-model")
            self.assertEqual(report["summary"]["total"], 4)
            self.assertEqual(
                {finding["rule"] for finding in report["findings"]},
                {"SEC001", "SEC002", "COR001", "COR002"},
            )
            self.assertEqual(store.get_run("mock-http")["status"], "completed")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
