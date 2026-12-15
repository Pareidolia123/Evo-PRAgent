"""Turn replay failures into versioned Prompt/Skill candidates."""

from __future__ import annotations

from typing import Any

from ..agents.strategy import load_strategy
from ..domain.strategy import (
    normalize_policy,
    normalize_prompt,
    normalize_skill,
)
from .cases import ReplayCase
from .evaluator import evaluate_policy


def _verification_docs(steps: list[Any]) -> list[dict[str, str]]:
    docs: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in steps:
        if isinstance(item, dict):
            value = str(item.get("step", "")).strip()
            description = str(item.get("description", "")).strip()
        else:
            value = str(item).strip()
            description = ""
        if not value or value in seen:
            continue
        seen.add(value)
        docs.append({"step": value, "description": description or f"run {value}"})
    return docs


class ProposalGenerator:
    """Create a candidate artifact from one replay case and its failure mode."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.store = engine.store

    def _skill_base(self) -> dict[str, Any]:
        _, _, skills, _ = load_strategy(self.store)
        if skills:
            return dict(skills[0])
        return normalize_skill(
            {
                "name": "core-review",
                "domain": "all",
                "instructions": "Scan the added lines, verify evidence, then finish.",
                "add_rules": [],
                "require_verification": False,
                "verification_steps": [],
                "source_cases": [],
            }
        )

    def from_case(
        self,
        case: ReplayCase | dict[str, Any],
        policy: dict[str, Any],
    ) -> dict[str, Any] | None:
        item = case if isinstance(case, ReplayCase) else ReplayCase.from_dict(case)
        normalized_policy = normalize_policy(policy)
        if item.kind == "missed":
            evaluation = evaluate_policy(normalized_policy, [item])
            missing = sorted({entry["rule"] for entry in evaluation["false_negatives"]})
            if not missing:
                return None
            base = self._skill_base()
            body = normalize_skill(
                {
                    **base,
                    "add_rules": sorted(set(base.get("add_rules", [])) | set(missing)),
                    "source_cases": list(base.get("source_cases", [])) + [item.id],
                }
            )
            reason = (
                f"replay {item.id} @ {item.code_version}: missed {', '.join(missing)}; "
                f"add rules to skill {body['name']}"
            )
            return self.engine.propose("skill", body["name"], body, reason=reason)

        if item.kind == "false_positive":
            evaluation = evaluate_policy(normalized_policy, [item])
            extra = sorted({entry["rule"] for entry in evaluation["false_positives"]})
            if not extra:
                return None
            prompt, _, _, _ = load_strategy(self.store)
            body = normalize_prompt(
                {
                    **prompt,
                    "suppress_rules": sorted(set(prompt.get("suppress_rules", [])) | set(extra)),
                    "source_cases": list(prompt.get("source_cases", [])) + [item.id],
                }
            )
            reason = (
                f"replay {item.id} @ {item.code_version}: false positive {', '.join(extra)}; "
                f"suppress rules in prompt {body['name']}"
            )
            return self.engine.propose("prompt", body["name"], body, reason=reason)

        if item.kind == "bad_fix":
            base = self._skill_base()
            if not base.get("require_verification"):
                steps = list(base.get("verification_steps", []))
                steps.extend(item.verification_steps or ("compile:python", "rescan:enabled"))
                body = normalize_skill(
                    {
                        **base,
                        "require_verification": True,
                        "verification_steps": _verification_docs(steps),
                        "source_cases": list(base.get("source_cases", [])) + [item.id],
                    }
                )
            else:
                body = normalize_skill(
                    {
                        **base,
                        "verification_steps": _verification_docs(
                            list(base.get("verification_steps", []))
                            + list(item.verification_steps)
                        ),
                        "source_cases": list(base.get("source_cases", [])) + [item.id],
                    }
                )
            reason = (
                f"replay bad fix {item.id} @ {item.code_version}: require verification "
                f"({', '.join(item.verification_steps)}) in skill {body['name']}"
            )
            return self.engine.propose("skill", body["name"], body, reason=reason)

        return None
