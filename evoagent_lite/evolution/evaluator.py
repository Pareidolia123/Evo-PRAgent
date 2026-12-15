"""Deterministic replay evaluator for policies and prompt/skill strategies."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

from ..domain.diff import added_lines, parse_diff
from ..domain.rules import matched_rules
from ..domain.strategy import apply_strategy, normalize_policy
from .cases import ReplayCase


def _coerce(item: ReplayCase | dict[str, Any]) -> ReplayCase:
    return item if isinstance(item, ReplayCase) else ReplayCase.from_dict(item)


def dataset_hash(cases: Iterable[ReplayCase | dict[str, Any]]) -> str:
    payload = [_coerce(case).to_dict() for case in cases]
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def expected_findings(case: ReplayCase) -> set[tuple[str, str, int]]:
    return {
        (str(item["rule"]), str(item["path"]), int(item["line"]))
        for item in case.expected
    }


def predicted_findings(policy: dict[str, Any], diff_text: str) -> set[tuple[str, str, int]]:
    enabled = set(policy.get("rules", []))
    floor = float(policy.get("min_confidence", 0.0))
    predicted: set[tuple[str, str, int]] = set()
    for file in parse_diff(diff_text):
        for line, text in added_lines(file):
            for rule in matched_rules(text):
                if rule.id in enabled and rule.confidence >= floor:
                    predicted.add((rule.id, file.path, line))
    return predicted


def evaluate_policy(
    policy: dict[str, Any],
    cases: Iterable[ReplayCase | dict[str, Any]],
) -> dict[str, Any]:
    """Score review precision/recall; bad-fix cases are checked separately."""
    normalized = normalize_policy(policy)
    items = [_coerce(case) for case in cases]
    review_items = [case for case in items if case.kind != "bad_fix"]
    tp = fp = fn = 0
    false_negatives: list[dict[str, Any]] = []
    false_positives: list[dict[str, Any]] = []
    for case in review_items:
        expected = expected_findings(case)
        predicted = predicted_findings(normalized, case.diff)
        hit = expected & predicted
        missing = expected - predicted
        extra = predicted - expected
        tp += len(hit)
        fn += len(missing)
        fp += len(extra)
        for rule, path, line in sorted(missing):
            false_negatives.append(
                {
                    "case": case.id,
                    "rule": rule,
                    "path": path,
                    "line": line,
                    "code_version": case.code_version,
                }
            )
        for rule, path, line in sorted(extra):
            false_positives.append(
                {
                    "case": case.id,
                    "rule": rule,
                    "path": path,
                    "line": line,
                    "code_version": case.code_version,
                }
            )
    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    f1 = (2 * precision * recall / (precision + recall)) if precision + recall else 0.0
    return {
        "cases": len(review_items),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": round(precision, 6),
        "recall": round(recall, 6),
        "f1": round(f1, 6),
        "false_negatives": false_negatives,
        "false_positives": false_positives,
    }


def _compile_check(fix_diff: str) -> tuple[bool, str]:
    chunks: list[str] = []
    for file in parse_diff(fix_diff):
        chunks.extend(text for _, text in added_lines(file))
    if not chunks:
        return False, "fix diff contains no added code"
    try:
        compile("\n".join(chunks), "<replay-fix>", "exec")
    except SyntaxError as exc:
        return False, f"fix does not compile: {exc.msg}"
    return True, "fix compiles"


def run_verification_step(
    step: str,
    fix_diff: str,
    policy: dict[str, Any],
) -> tuple[bool, str]:
    """Execute one portable verification step recorded with a replay case."""
    if step == "compile:python":
        return _compile_check(fix_diff)
    if step == "rescan:enabled":
        rules = set(policy.get("rules", []))
        floor = float(policy.get("min_confidence", 0.0))
        hits = []
        for file in parse_diff(fix_diff):
            for line, text in added_lines(file):
                for rule in matched_rules(text):
                    if rule.id in rules and rule.confidence >= floor:
                        hits.append(f"{rule.id}@{file.path}:{line}")
        if hits:
            return False, "fix still triggers enabled rules: " + ", ".join(hits)
        return True, "no enabled rule fires on the fixed code"
    if step.startswith("rescan:"):
        wanted = {item.strip() for item in step.split(":", 1)[1].split(",") if item.strip()}
        hits = []
        for file in parse_diff(fix_diff):
            for line, text in added_lines(file):
                for rule in matched_rules(text):
                    if rule.id in wanted:
                        hits.append(f"{rule.id}@{file.path}:{line}")
        if hits:
            return False, "fix still matches: " + ", ".join(hits)
        return True, "fixed code no longer matches the target rules"
    return False, f"unsupported verification step: {step}"


def verify_fix(
    case: ReplayCase,
    policy: dict[str, Any],
    *,
    require_verification: bool,
    steps: Iterable[str] = (),
) -> dict[str, Any]:
    if not require_verification:
        return {
            "case": case.id,
            "checked": False,
            "accepted": True,
            "rejected": False,
            "steps": [],
            "reason": "verification not enabled",
        }
    if not case.fix_diff:
        return {
            "case": case.id,
            "checked": False,
            "accepted": True,
            "rejected": False,
            "steps": [],
            "reason": "case has no fix diff",
        }
    chosen = list(steps) or list(case.verification_steps)
    results = []
    for step in chosen:
        passed, detail = run_verification_step(step, case.fix_diff, policy)
        results.append({"step": step, "passed": passed, "detail": detail})
        if not passed:
            return {
                "case": case.id,
                "checked": True,
                "accepted": False,
                "rejected": True,
                "steps": results,
                "reason": detail,
            }
    return {
        "case": case.id,
        "checked": True,
        "accepted": True,
        "rejected": False,
        "steps": results,
        "reason": "all verification steps passed",
    }


def evaluate_strategy(
    policy: dict[str, Any],
    prompt: dict[str, Any],
    skills: list[dict[str, Any]],
    cases: Iterable[ReplayCase | dict[str, Any]],
) -> dict[str, Any]:
    normalized = normalize_policy(policy)
    effective = apply_strategy(normalized, prompt, skills)
    items = [_coerce(case) for case in cases]
    review = evaluate_policy(effective, items)
    require_verification = any(bool(skill.get("require_verification")) for skill in skills)
    steps: list[str] = []
    for skill in skills:
        for step in skill.get("verification_steps", []):
            value = step.get("step") if isinstance(step, dict) else step
            if value and str(value) not in steps:
                steps.append(str(value))
    bad_fix_results = [
        verify_fix(
            case,
            effective,
            require_verification=require_verification,
            steps=steps,
        )
        for case in items
        if case.kind == "bad_fix"
    ]
    checked = sum(1 for item in bad_fix_results if item["checked"])
    rejected = sum(1 for item in bad_fix_results if item["rejected"])
    review["bad_fix"] = {
        "cases": len(bad_fix_results),
        "checked": checked,
        "rejected": rejected,
        "accepted": len(bad_fix_results) - rejected,
        "results": bad_fix_results,
    }
    review["policy"] = effective
    review["strategy"] = {
        "prompt": prompt.get("name"),
        "skills": [skill.get("name") for skill in skills],
        "require_verification": require_verification,
    }
    return review
