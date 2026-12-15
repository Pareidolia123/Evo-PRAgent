"""Versioned strategies: policy, Prompt artifacts and Skill artifacts.

A policy is the executable rule set of the deterministic RuleModel. Prompt and
Skill artifacts are versioned strategy documents; in the lite project their
structured fields (suppress_rules / add_rules / require_verification) make the
effect of a candidate measurable in offline replay, while their text
instructions are injected into the real-model path.
"""

from __future__ import annotations

from typing import Any, Iterable

from .rules import RULES_BY_ID


def normalize_policy(body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ValueError("policy must be an object")
    rules = body.get("rules", [])
    if not isinstance(rules, list) or not all(isinstance(rule, str) for rule in rules):
        raise ValueError("policy rules must be a list of strings")
    unknown = sorted(set(rules) - set(RULES_BY_ID))
    if unknown:
        raise ValueError(f"unknown rules: {', '.join(unknown)}")
    floor = float(body.get("min_confidence", 0.55))
    if not 0.0 <= floor <= 1.0:
        raise ValueError("min_confidence must be between 0 and 1")
    return {"rules": sorted(set(rules)), "min_confidence": floor}


def _rule_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{field} must be a list of strings")
    unknown = sorted(set(value) - set(RULES_BY_ID))
    if unknown:
        raise ValueError(f"unknown rules in {field}: {', '.join(unknown)}")
    return sorted(set(value))


def _cases(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("source_cases must be a list")
    return [str(item) for item in value]


def normalize_prompt(body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ValueError("prompt must be an object")
    name = str(body.get("name", "worker"))
    role = str(body.get("role", "worker"))
    instructions = str(body.get("instructions", "")).strip()
    if not instructions:
        raise ValueError("prompt instructions must not be empty")
    return {
        "kind": "prompt",
        "name": name,
        "role": role,
        "instructions": instructions,
        "suppress_rules": _rule_list(body.get("suppress_rules", []), "suppress_rules"),
        "source_cases": _cases(body.get("source_cases", [])),
    }


def normalize_skill(body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ValueError("skill must be an object")
    name = str(body.get("name", "")).strip()
    if not name:
        raise ValueError("skill name must not be empty")
    domain = str(body.get("domain", "all"))
    if domain not in ("security", "correctness", "all"):
        raise ValueError("skill domain must be security, correctness or all")
    steps = body.get("verification_steps", [])
    if not isinstance(steps, list) or not all(isinstance(step, dict) for step in steps):
        raise ValueError("verification_steps must be a list of objects")
    return {
        "kind": "skill",
        "name": name,
        "domain": domain,
        "instructions": str(body.get("instructions", "")).strip(),
        "add_rules": _rule_list(body.get("add_rules", []), "add_rules"),
        "require_verification": bool(body.get("require_verification", False)),
        "verification_steps": [dict(step) for step in steps],
        "source_cases": _cases(body.get("source_cases", [])),
    }


def normalize_artifact(kind: str, body: dict[str, Any]) -> dict[str, Any]:
    if kind == "prompt":
        return normalize_prompt(body)
    if kind == "skill":
        return normalize_skill(body)
    raise ValueError(f"unknown artifact kind: {kind}")


def apply_strategy(
    policy: dict[str, Any],
    prompt: dict[str, Any] | None,
    skills: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    """Return the executable rule policy after applying Prompt/Skill artifacts."""
    base = normalize_policy(policy)
    enabled = set(base["rules"])
    for skill in skills:
        enabled.update(normalize_skill(skill)["add_rules"])
    if prompt is not None:
        enabled.difference_update(normalize_prompt(prompt)["suppress_rules"])
    return {"rules": sorted(enabled), "min_confidence": base["min_confidence"]}
