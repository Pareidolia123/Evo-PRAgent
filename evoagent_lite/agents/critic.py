"""Critic role: independent keep/drop decisions over candidate findings."""

from __future__ import annotations

from typing import Any

from ..context.manager import ContextManager
from ..domain.diff import Batch
from ..infrastructure.models import Model
from ..runtime.engine import Runtime


class CriticAgent:
    def __init__(
        self,
        *,
        runtime: Runtime,
        model: Model,
        context_manager: ContextManager,
        policy: dict[str, Any],
    ) -> None:
        self.runtime = runtime
        self.model = model
        self.context_manager = context_manager
        self.policy = policy

    def review(
        self, batch: Batch, candidates: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if not candidates:
            return [], {"kept": 0, "dropped": 0, "decisions": []}
        context = self.context_manager.critic_context(batch, candidates, self.policy)
        self.runtime.charge(1)
        action = self.model.decide("critic", context, [])
        raw = action.get("decisions", []) if isinstance(action, dict) else []
        by_index: dict[int, dict[str, Any]] = {}
        if isinstance(raw, list):
            for decision in raw:
                if not isinstance(decision, dict):
                    continue
                try:
                    index = int(decision.get("index"))
                except (TypeError, ValueError):
                    continue
                verdict = str(decision.get("verdict", "")).lower()
                if verdict in ("keep", "drop"):
                    by_index[index] = decision
        kept: list[dict[str, Any]] = []
        decisions: list[dict[str, Any]] = []
        for index, candidate in enumerate(candidates):
            decision = by_index.get(index)
            verdict = str(decision.get("verdict", "drop")) if decision else "drop"
            reason = str(decision.get("reason", "")) if decision else "missing critic decision"
            entry = dict(candidate)
            entry["_source"] = candidate.get("_source") or candidate.get("source") or ""
            if verdict == "keep":
                kept.append(entry)
            decisions.append({"index": index, "verdict": verdict, "reason": reason})
        stats = {
            "kept": len(kept),
            "dropped": len(candidates) - len(kept),
            "decisions": decisions,
        }
        return kept, stats
