"""Small, dependency-free web console for EvoAgent-Lite.

The server binds to localhost by default and exposes a handful of JSON
endpoints used by ``static/index.html``. API keys are read from the process
environment and are never rendered into the page or returned by an endpoint.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from ..infrastructure import ModelError, OpenAICompatibleModel, RuleModel, Store
from ..review import ReviewPipeline
from ..runtime import BudgetPaused, RunConflict

MAX_BODY_BYTES = 8 * 1024 * 1024
DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
STATIC_DIR = Path(__file__).resolve().with_name("static")
DEFAULT_DEMO_DIFF = Path(__file__).resolve().parents[2] / "examples" / "demo.diff"


class WebApp:
    """State shared by the HTTP handler and its background review calls."""

    def __init__(
        self,
        db_path: str | Path = ".evoagent-lite.db",
        demo_diff: str | Path | None = None,
    ):
        self.db_path = Path(db_path)
        self.demo_diff = Path(demo_diff) if demo_diff is not None else DEFAULT_DEMO_DIFF
        self.store = Store(str(self.db_path))
        self.lock = threading.Lock()
        self.html_path = STATIC_DIR / "index.html"

    # ------------------------------------------------------------------ models
    @staticmethod
    def _api_key() -> str:
        key = (os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
        if not key:
            raise ValueError(
                "DeepSeek API key is not configured; export DEEPSEEK_API_KEY before "
                "starting the server"
            )
        return key

    def _model_for_choice(self, choice: str | None) -> RuleModel | OpenAICompatibleModel:
        name = (choice or "rule").strip().lower()
        if name == "rule":
            return RuleModel()
        if name == "deepseek":
            base_url = os.environ.get("DEEPSEEK_BASE_URL", DEFAULT_DEEPSEEK_BASE_URL).strip()
            model_name = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat").strip()
            return OpenAICompatibleModel(base_url or DEFAULT_DEEPSEEK_BASE_URL, model_name, self._api_key())
        raise ValueError(f"unknown model {name!r}; expected 'rule' or 'deepseek'")

    def _model_for_run(self, meta: dict[str, Any]) -> RuleModel | OpenAICompatibleModel:
        name = str(meta.get("model") or "")
        if name == "rule":
            return RuleModel()
        if name.startswith("openai:"):
            model_name = name[len("openai:") :]
            base_url = (
                os.environ.get("DEEPSEEK_BASE_URL")
                or os.environ.get("OPENAI_BASE_URL")
                or DEFAULT_DEEPSEEK_BASE_URL
            )
            return OpenAICompatibleModel(base_url.strip(), model_name, self._api_key())
        raise ValueError(f"cannot resume model {name!r} from the web console; use the CLI")

    # ------------------------------------------------------------------- views
    def health(self) -> dict[str, Any]:
        configured = bool(
            (os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
        )
        return {
            "ok": True,
            "models": ["rule", "deepseek"],
            "deepseek_configured": configured,
            "db": str(self.db_path),
        }

    def demo(self) -> dict[str, Any]:
        try:
            diff = self.demo_diff.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"cannot read demo diff: {exc}") from exc
        return {"filename": self.demo_diff.name, "diff": diff}

    def run_payload(self, run_id: str) -> dict[str, Any]:
        row = self.store.get_run(run_id)
        if row is None:
            raise KeyError(run_id)
        report = None
        if row.get("report_json"):
            try:
                report = json.loads(row["report_json"])
            except (TypeError, json.JSONDecodeError):
                report = None
        meta = json.loads(row.get("meta_json") or "{}")
        return {
            "run_id": run_id,
            "status": row["status"],
            "used": int(row["used"]),
            "budget": int(row["budget"]),
            "report": report,
            "model": meta.get("model"),
        }

    @staticmethod
    def _integer(value: Any, name: str, default: int) -> int:
        if value is None or value == "":
            value = default
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{name} must be an integer") from exc

    # --------------------------------------------------------------- mutations
    def review(self, payload: dict[str, Any]) -> dict[str, Any]:
        diff = payload.get("diff")
        if not isinstance(diff, str) or not diff.strip():
            raise ValueError("diff is empty")
        budget = self._integer(payload.get("budget"), "budget", 100)
        if budget < 0 or budget > 100000:
            raise ValueError("budget must be between 0 and 100000")
        tenant = str(payload.get("tenant") or "default").strip() or "default"
        repo = str(payload.get("repo") or "local").strip() or "local"
        run_id = uuid.uuid4().hex[:12]
        pipeline = ReviewPipeline(self.store, model=self._model_for_choice(payload.get("model")))
        with self.lock:
            try:
                pipeline.run(diff, budget=budget, tenant=tenant, repo=repo, run_id=run_id)
            except BudgetPaused:
                pass
            return self.run_payload(run_id)

    def resume(self, payload: dict[str, Any]) -> dict[str, Any]:
        run_id = str(payload.get("run_id") or "").strip()
        if not run_id:
            raise ValueError("run_id is required")
        extra_budget = self._integer(payload.get("extra_budget"), "extra_budget", 0)
        if extra_budget < 0 or extra_budget > 100000:
            raise ValueError("extra_budget must be between 0 and 100000")
        row = self.store.get_run(run_id)
        if row is None:
            raise KeyError(run_id)
        meta = json.loads(row.get("meta_json") or "{}")
        pipeline = ReviewPipeline(
            self.store,
            model=self._model_for_run(meta),
            memory=bool(meta.get("memory", True)),
        )
        with self.lock:
            try:
                pipeline.resume(run_id, extra_budget=extra_budget)
            except BudgetPaused:
                pass
            return self.run_payload(run_id)

    # ------------------------------------------------------------------ server
    def make_server(self, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
        app = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                sys.stderr.write(f"[web] {self.command} {self.path}\n")

            def _json(self, payload: dict[str, Any], status: int = 200) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _html(self) -> None:
                try:
                    body = app.html_path.read_bytes()
                except OSError as exc:
                    raise RuntimeError(f"static page is missing: {exc}") from exc
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _error(self, exc: Exception) -> None:
                if isinstance(exc, KeyError):
                    status, message = 404, f"not found: {exc.args[0] if exc.args else exc}"
                elif isinstance(exc, RunConflict):
                    status, message = 409, str(exc)
                elif isinstance(exc, ModelError):
                    status, message = 502, str(exc)
                elif isinstance(exc, ValueError):
                    status, message = 400, str(exc)
                elif isinstance(exc, sqlite3.Error):
                    status, message = 500, f"database error: {exc}"
                else:
                    traceback.print_exc()
                    status, message = 500, "internal server error"
                self._json({"error": message}, status)

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                parsed = urlparse(self.path)
                path = parsed.path
                try:
                    if path in ("/", "/index.html"):
                        self._html()
                    elif path == "/favicon.ico":
                        self.send_response(204)
                        self.end_headers()
                    elif path == "/api/health":
                        self._json(app.health())
                    elif path == "/api/demo":
                        self._json(app.demo())
                    elif path == "/api/runs":
                        query = parse_qs(parsed.query)
                        limit = 20
                        if "limit" in query:
                            try:
                                limit = int(query["limit"][0])
                            except ValueError as exc:
                                raise ValueError("limit must be an integer") from exc
                        limit = max(1, min(limit, 100))
                        self._json({"runs": app.store.list_runs(limit=limit)})
                    elif path.startswith("/api/run/"):
                        run_id = unquote(path[len("/api/run/") :]).strip()
                        if not run_id:
                            raise ValueError("run_id is required")
                        self._json(app.run_payload(run_id))
                    else:
                        self._json({"error": "not found"}, 404)
                except Exception as exc:  # keep the console open on bad requests
                    self._error(exc)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    raise ValueError("empty request body")
                if length > MAX_BODY_BYTES:
                    raise ValueError("request body is too large")
                raw = self.rfile.read(length)
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise ValueError("request body is not valid JSON") from exc
                if not isinstance(data, dict):
                    raise ValueError("request body must be a JSON object")
                return data

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                path = urlparse(self.path).path
                try:
                    payload = self._read_json()
                    if path == "/api/review":
                        self._json(app.review(payload))
                    elif path == "/api/resume":
                        self._json(app.resume(payload))
                    else:
                        self._json({"error": "not found"}, 404)
                except Exception as exc:
                    self._error(exc)

        server = ThreadingHTTPServer((host, int(port)), Handler)
        server.daemon_threads = True
        return server


def run_web(
    db_path: str | Path = ".evoagent-lite.db",
    host: str = "127.0.0.1",
    port: int = 8765,
    demo_diff: str | Path | None = None,
) -> int:
    app = WebApp(db_path=db_path, demo_diff=demo_diff)
    server = app.make_server(host=host, port=port)
    shown_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    print(f"EvoAgent-Lite console: http://{shown_host}:{server.server_address[1]}/")
    print("Press Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()
    return 0


__all__ = ["WebApp", "run_web"]
