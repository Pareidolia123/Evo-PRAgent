"""Model protocol: a deterministic rule-driven model and an optional HTTP model."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Protocol

from ..domain.findings import SEVERITY_RANK

_LEAD_PROTOCOL = (
    'Finish with {"action":"final","delegations":[{"worker":"security","files":[...]},'
    '{"worker":"correctness","files":[...]}]}.'
)
_WORKER_PROTOCOL = (
    'Call {"action":"tool","tool":"scan_patterns","args":{"domain":"<domain>"}} first, '
    'optionally {"action":"tool","tool":"read_context","args":{"path":"...","line":N}}, '
    'then finish with {"action":"final","findings":[{"rule","path","line","severity",'
    '"message","confidence","evidence":{"observation":N,"tool":"scan_patterns","quote":"..."}}]}.'
)
_CRITIC_PROTOCOL = (
    'Finish with {"action":"final","decisions":[{"index":N,"verdict":"keep"|"drop","reason":"..."}]} '
    "covering every finding index."
)


class ModelError(RuntimeError):
    pass


class Model(Protocol):
    name: str

    def decide(self, role: str, context: dict[str, Any], history: list[dict[str, Any]]) -> dict[str, Any]:
        ...


def _observation_entries(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [entry for entry in history if entry.get("type") == "observation"]


class RuleModel:
    """Plays each role from the observations a worker has collected.

    This is not an LLM: it exists so the full pipeline (tools, roles, gates,
    checkpoints, budgets) runs and can be tested without an API key.
    """

    name = "rule"

    def decide(self, role: str, context: dict[str, Any], history: list[dict[str, Any]]) -> dict[str, Any]:
        if role == "lead":
            return self._lead(context)
        if role == "worker":
            return self._worker(context, history)
        if role == "critic":
            return self._critic(context)
        raise ModelError(f"unknown role: {role}")

    @staticmethod
    def _lead(context: dict[str, Any]) -> dict[str, Any]:
        files = [f["path"] for f in context.get("files", []) if not f.get("binary")]
        delegations = (
            [
                {"worker": "security", "files": files},
                {"worker": "correctness", "files": files},
            ]
            if files
            else []
        )
        return {"action": "final", "delegations": delegations}

    def _worker(self, context: dict[str, Any], history: list[dict[str, Any]]) -> dict[str, Any]:
        domain = context.get("domain") or "security"
        policy = context.get("policy", {})
        observations = context.get("observations") or _observation_entries(history)
        scan = next(
            (
                entry
                for entry in reversed(observations)
                if entry.get("tool") == "scan_patterns"
                and (entry.get("args", {}) or {}).get("domain") == domain
            ),
            None,
        )
        if scan is None:
            return {"action": "tool", "tool": "scan_patterns", "args": {"domain": domain}}
        scan_payload = scan.get("result") or scan.get("summary") or {}
        hits = scan_payload.get("hits", []) if isinstance(scan_payload, dict) else []
        if not hits:
            return {"action": "final", "findings": []}
        top = max(
            hits,
            key=lambda hit: (
                SEVERITY_RANK.get(hit.get("severity", "low"), 0),
                float(hit.get("confidence", 0.0)),
                hit.get("path", ""),
                hit.get("line", 0),
            ),
        )
        already_read = any(
            entry.get("tool") == "read_context"
            and entry.get("args", {}).get("path") == top.get("path")
            and entry.get("args", {}).get("line") == top.get("line")
            for entry in observations
        )
        if not already_read:
            return {
                "action": "tool",
                "tool": "read_context",
                "args": {"path": top.get("path"), "line": top.get("line")},
            }
        floor = float(policy.get("min_confidence", 0.0))
        findings = []
        for hit in hits:
            if float(hit.get("confidence", 0.0)) < floor:
                continue
            findings.append(
                {
                    "rule": hit.get("rule"),
                    "path": hit.get("path"),
                    "line": hit.get("line"),
                    "severity": hit.get("severity"),
                    "message": hit.get("message"),
                    "confidence": hit.get("confidence"),
                    "evidence": {
                        "observation": scan.get("index"),
                        "tool": "scan_patterns",
                        "quote": hit.get("quote"),
                    },
                }
            )
        return {"action": "final", "findings": findings}

    @staticmethod
    def _critic(context: dict[str, Any]) -> dict[str, Any]:
        policy = context.get("policy", {})
        floor = float(policy.get("min_confidence", 0.0))
        changed = context.get("changed_lines", {})
        decisions: list[dict[str, Any]] = []
        for index, finding in enumerate(context.get("findings", [])):
            evidence = finding.get("evidence") if isinstance(finding.get("evidence"), dict) else {}
            line = finding.get("line")
            reason = "ok"
            verdict = "keep"
            if not str(evidence.get("quote", "")).strip():
                verdict, reason = "drop", "missing evidence quote"
            elif line not in changed.get(finding.get("path"), []):
                verdict, reason = "drop", "line not present in diff"
            elif float(finding.get("confidence", 0.0)) < floor:
                verdict, reason = "drop", "confidence below policy floor"
            elif finding.get("severity") not in SEVERITY_RANK:
                verdict, reason = "drop", "unknown severity"
            decisions.append({"index": index, "verdict": verdict, "reason": reason})
        return {"action": "final", "decisions": decisions}


class OpenAICompatibleModel:
    """Minimal chat-completions client for any OpenAI-compatible endpoint."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str,
        timeout: int = 60,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.name = f"openai:{model}"

    def decide(self, role: str, context: dict[str, Any], history: list[dict[str, Any]]) -> dict[str, Any]:
        if role not in ("lead", "worker", "critic"):
            raise ModelError(f"unknown role: {role}")
        protocol = {"lead": _LEAD_PROTOCOL, "worker": _WORKER_PROTOCOL, "critic": _CRITIC_PROTOCOL}[role]
        system = (
            f"You are the {role} in a multi-agent code-review pipeline. "
            f"{context.get('instructions', '')} Respond with exactly one JSON object, no prose. {protocol}"
        )
        user = {
            "context": context,
            "recent_history": self._history_view(history),
        }
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
            ],
        }
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ModelError(f"model request failed: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise ModelError("model endpoint returned non-JSON") from exc
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ModelError("unexpected chat-completions response") from exc
        action = _extract_json(content)
        if not isinstance(action, dict) or "action" not in action:
            raise ModelError("model did not return an action object")
        return action

    @staticmethod
    def _history_view(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        view = []
        for entry in history[-8:]:
            if entry.get("type") == "observation":
                view.append(
                    {
                        "type": "observation",
                        "index": entry.get("index"),
                        "tool": entry.get("tool"),
                        "args": entry.get("args"),
                        "ref": entry.get("ref"),
                        "note": "full result is in the tool-result index; call read_ref with ref",
                    }
                )
            else:
                view.append(entry)
        return view


def _extract_json(content: str) -> Any:
    text = content.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.endswith("```"):
            text = text[:-3]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise ModelError("model response did not contain JSON")
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise ModelError("model response was not valid JSON") from exc
