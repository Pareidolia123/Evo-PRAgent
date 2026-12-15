"""A small, deterministic rule set used by the demo workers and replay evaluator.

In the lite version the rule set doubles as the "prompt/skill" being evolved:
a policy is a JSON object naming enabled rules plus a confidence floor. That
keeps the version/gate/rollback mechanics testable without an LLM call.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .findings import SEVERITY_RANK


@dataclass(frozen=True)
class Rule:
    id: str
    domain: str
    severity: str
    confidence: float
    message: str
    pattern: re.Pattern[str]


RULES: tuple[Rule, ...] = (
    Rule(
        "SEC001",
        "security",
        "high",
        0.90,
        "Dynamic code execution (eval/exec) on input",
        re.compile(r"\b(?:eval|exec)\s*\("),
    ),
    Rule(
        "SEC002",
        "security",
        "high",
        0.88,
        "Hardcoded credential",
        re.compile(r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token)\s*=\s*[\"'][^\"']{4,}[\"']"),
    ),
    Rule(
        "SEC003",
        "security",
        "high",
        0.82,
        "SQL statement built with string interpolation",
        re.compile(r"\bexecute\s*\(\s*(?:f[\"']|[\"'][^\"']*[\"']\s*(?:%|\+)|[\"'][^\"']*[\"']\s*\.format\()"),
    ),
    Rule(
        "COR001",
        "correctness",
        "medium",
        0.80,
        "Bare except swallows every error",
        re.compile(r"^\s*except\s*:"),
    ),
    Rule(
        "COR002",
        "correctness",
        "medium",
        0.70,
        "Mutable default argument",
        re.compile(r"\bdef\s+\w+\([^)]*=\s*(?:\[\]|\{\}|set\(\)|dict\(\))"),
    ),
    Rule(
        "COR003",
        "correctness",
        "low",
        0.60,
        "Equality comparison with None",
        re.compile(r"(?:==|!=)\s*None\b"),
    ),
)

RULES_BY_ID = {rule.id: rule for rule in RULES}
DEFAULT_POLICY = {
    "rules": sorted(rule.id for rule in RULES if rule.id not in ("SEC003", "COR003")),
    "min_confidence": 0.55,
}


def matched_rules(text: str) -> list[Rule]:
    return [rule for rule in RULES if rule.pattern.search(text)]


def risk(text: str) -> tuple[int, float]:
    """Sort key for context prioritisation: severity then confidence."""
    hits = matched_rules(text)
    if not hits:
        return 0, 0.0
    return max((SEVERITY_RANK.get(rule.severity, 0), rule.confidence) for rule in hits)


def scan_text(text: str, policy: dict) -> list[Rule]:
    enabled = set(policy.get("rules", []))
    floor = float(policy.get("min_confidence", 0.0))
    return [
        rule
        for rule in matched_rules(text)
        if rule.id in enabled and rule.confidence >= floor
    ]
