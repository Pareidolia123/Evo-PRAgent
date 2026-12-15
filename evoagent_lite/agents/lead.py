"""Lead role: one planning call that delegates changed files to domain workers."""

from __future__ import annotations

from typing import Any

from ..context.manager import ContextManager
from ..domain.diff import FileDiff
from ..infrastructure.models import Model
from ..runtime.engine import Runtime


class LeadAgent:
    def __init__(
        self,
        *,
        runtime: Runtime,
        model: Model,
        context_manager: ContextManager,
        objective: str,
        policy: dict[str, Any],
    ) -> None:
        self.runtime = runtime
        self.model = model
        self.context_manager = context_manager
        self.objective = objective
        self.policy = policy

    def plan(self, files: list[FileDiff]) -> list[dict[str, Any]]:
        context = self.context_manager.lead_context(files, self.objective, self.policy)
        self.runtime.charge(1)
        action = self.model.decide("lead", context, [])
        delegations = action.get("delegations", []) if isinstance(action, dict) else []
        return normalize_delegations(delegations, files)


def normalize_delegations(
    delegations: Any, files: list[FileDiff]
) -> list[dict[str, Any]]:
    paths = [file.path for file in files if not file.binary]
    path_set = set(paths)
    assignments: dict[str, tuple[str, ...]] = {}
    if isinstance(delegations, list):
        for item in delegations:
            if not isinstance(item, dict):
                continue
            worker = str(item.get("worker", ""))
            if worker not in ("security", "correctness"):
                continue
            assigned = item.get("files")
            if not isinstance(assigned, list):
                continue
            valid = tuple(path for path in assigned if path in path_set)
            if not valid:
                continue
            previous = assignments.get(worker, ())
            seen = set(previous)
            assignments[worker] = previous + tuple(path for path in valid if path not in seen)
    if not assignments and paths:
        assignments = {"security": tuple(paths), "correctness": tuple(paths)}
    elif paths:
        for worker in ("security", "correctness"):
            if worker not in assignments:
                assignments[worker] = tuple(paths)
    return [
        {"worker": worker, "files": list(assigned)}
        for worker, assigned in sorted(assignments.items())
    ]
