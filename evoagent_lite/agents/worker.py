"""Bounded ReAct-style worker loop with per-step checkpoints and a tool-result index."""

from __future__ import annotations

from typing import Any

from ..context.manager import ContextManager
from ..domain.findings import Finding
from ..infrastructure.models import Model, ModelError
from ..review.tools import ReviewTools
from ..runtime.engine import Runtime, StepLimit


def observations_from_history(
    history: list[dict[str, Any]],
    runtime: Runtime | None = None,
    session: str | None = None,
) -> list[dict[str, Any]]:
    observations: list[dict[str, Any]] = []
    for entry in history:
        if entry.get("type") != "observation":
            continue
        result = entry.get("result")
        if result is None and runtime is not None and session is not None:
            stored = runtime.tool_result(session, int(entry.get("index", 0)))
            result = stored["result"] if stored else {}
        observations.append(
            {
                "index": entry.get("index"),
                "tool": entry.get("tool"),
                "args": entry.get("args", {}),
                "result": result if isinstance(result, dict) else {},
                "ref": entry.get("ref") or f"tool:{session}:{entry.get('index')}",
            }
        )
    return observations


class BoundedRole:
    """A worker (or any bounded role): ACT -> OBSERVE -> checkpoint, up to max_steps."""

    def __init__(
        self,
        *,
        runtime: Runtime,
        model: Model,
        tools: ReviewTools,
        session_name: str,
        role: str,
        domain: str | None,
        batch: Any,
        policy: dict[str, Any],
        objective: str,
        memories: list[dict[str, Any]],
        context_manager: ContextManager,
        max_steps: int,
        instructions: str | None = None,
    ):
        self.runtime = runtime
        self.model = model
        self.tools = tools
        self.session_name = session_name
        self.role = role
        self.domain = domain
        self.batch = batch
        self.policy = policy
        self.objective = objective
        self.memories = memories
        self.context_manager = context_manager
        self.max_steps = max(1, int(max_steps))
        self.instructions = instructions or (
            f"You are the {role} for domain {domain or 'general'}. "
            "Gather tool evidence, cite the observation index and quote it, then finish. "
            "Use read_ref to fetch summarized early code or tool results when needed."
        )

    def run(self) -> dict[str, Any]:
        state = self.runtime.load_session(self.session_name)
        if state is None:
            state = {"steps": 0, "history": [], "done": False, "output": None}
        if state.get("done") and state.get("output") is not None:
            return self._with_pending_observations(state["output"])

        while True:
            if int(state.get("steps", 0)) >= self.max_steps:
                raise StepLimit(
                    f"{self.session_name} exceeded max_steps={self.max_steps} without a final action"
                )
            observations = observations_from_history(state["history"], self.runtime, self.session_name)
            context = self.context_manager.build(
                role=self.role,
                domain=self.domain,
                batch=self.batch,
                policy=self.policy,
                observations=observations,
                memories=self.memories,
                objective=self.objective,
                tools=self.tools.catalog(),
                instructions=self.instructions,
                session=self.session_name,
            )
            self.runtime.charge(1)
            action = self.model.decide(self.role, context, state["history"])
            if not isinstance(action, dict):
                raise ModelError("model action must be an object")
            kind = action.get("action")
            if kind == "tool":
                tool_name = action.get("tool")
                if not isinstance(tool_name, str):
                    raise ModelError("tool action requires a tool name")
                args = action.get("args") or {}
                if not isinstance(args, dict):
                    raise ModelError("tool args must be an object")
                result = self.tools.registry.invoke(tool_name, args)
                index = len(observations)
                recorded = self.runtime.record_tool_result(
                    self.session_name, index, tool_name, args, result
                )
                state["history"].append({"type": "action", "action": action})
                state["history"].append(
                    {
                        "type": "observation",
                        "index": index,
                        "tool": tool_name,
                        "args": args,
                        "ref": recorded["ref"],
                        "digest": recorded["digest"],
                    }
                )
                state["steps"] = int(state.get("steps", 0)) + 1
                self.runtime.save_session(self.session_name, state)
                continue
            if kind == "final":
                raw_findings = action.get("findings", [])
                if not isinstance(raw_findings, list):
                    raise ModelError("final action findings must be a list")
                findings = []
                for index, raw in enumerate(raw_findings):
                    try:
                        findings.append(Finding.coerce(raw).to_dict())
                    except (ValueError, TypeError) as exc:
                        raise ModelError(f"invalid finding #{index}: {exc}") from exc
                state["history"].append({"type": "action", "action": action})
                state["steps"] = int(state.get("steps", 0)) + 1
                state["done"] = True
                state["output"] = {
                    "findings": findings,
                    "observations": observations_from_history(
                        state["history"], self.runtime, self.session_name
                    ),
                }
                self.runtime.save_session(self.session_name, state)
                return state["output"]
            raise ModelError(f"unknown action: {kind!r}")

    def _with_pending_observations(self, output: dict[str, Any]) -> dict[str, Any]:
        return output
