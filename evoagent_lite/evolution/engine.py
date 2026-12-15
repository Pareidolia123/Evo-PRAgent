"""Policy and Prompt/Skill evolution with validation and holdout gates."""

from __future__ import annotations

import json
from typing import Any, Iterable

from ..agents.strategy import (
    DEFAULT_PROMPT,
    default_skills,
    load_strategy,
)
from ..domain.rules import DEFAULT_POLICY
from ..domain.strategy import (
    normalize_artifact,
    normalize_policy,
    normalize_prompt,
    normalize_skill,
)
from ..infrastructure.sqlite_store import Store
from .cases import ReplayCase
from .evaluator import dataset_hash, evaluate_policy, evaluate_strategy


class PolicyEvolutionEngine:
    def __init__(self, store: Store, kind: str = "policy", name: str = "review"):
        self.store = store
        self.kind = kind
        self.name = name

    # ------------------------------------------------------------ versions
    def ensure_baseline(self, policy: dict[str, Any] | None = None) -> dict[str, Any]:
        active = self.store.active_version(self.kind, self.name)
        if active is not None:
            return active
        body = normalize_policy(policy or DEFAULT_POLICY)
        row = self.store.insert_version(
            self.kind, self.name, body, "baseline policy", status="candidate"
        )
        return self.store.activate_version(self.kind, self.name, int(row["version"]))

    def propose(
        self,
        *,
        add_rules: Iterable[str] = (),
        remove_rules: Iterable[str] = (),
        min_confidence: float | None = None,
        base_version: int | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        base = (
            self.store.get_version_by(self.kind, self.name, base_version)
            if base_version is not None
            else self.store.active_version(self.kind, self.name)
        )
        if base is None:
            base = self.ensure_baseline()
        body = dict(base["body"])
        rules = set(body.get("rules", []))
        rules.update(str(rule) for rule in add_rules)
        rules.difference_update(str(rule) for rule in remove_rules)
        candidate = normalize_policy(
            {
                "rules": sorted(rules),
                "min_confidence": float(
                    body.get("min_confidence", 0.55)
                    if min_confidence is None
                    else min_confidence
                ),
            }
        )
        if candidate == normalize_policy(body):
            raise ValueError("candidate does not change the policy")
        return self.store.insert_version(
            self.kind,
            self.name,
            candidate,
            reason or f"candidate based on version {base['version']}",
            status="candidate",
        )

    def propose_from_validation(
        self, validation_cases: list[ReplayCase | dict[str, Any]]
    ) -> dict[str, Any] | None:
        base = self.ensure_baseline()
        result = evaluate_policy(base["body"], validation_cases)
        missing = sorted({entry["rule"] for entry in result["false_negatives"]})
        if not missing:
            return None
        return self.propose(
            add_rules=missing,
            base_version=int(base["version"]),
            reason="auto: add rules for validation false negatives: " + ", ".join(missing),
        )

    def evaluate(
        self,
        version_id: int | str,
        validation_cases: list[ReplayCase | dict[str, Any]],
        holdout_cases: list[ReplayCase | dict[str, Any]],
    ) -> dict[str, Any]:
        version = self.store.get_version(int(version_id))
        if version is None:
            raise KeyError(version_id)
        if version["kind"] != self.kind or version["name"] != self.name:
            raise ValueError("version does not belong to this evolution track")
        if version["status"] != "candidate":
            raise ValueError("only candidate versions can be evaluated")
        baseline = self.store.active_version(self.kind, self.name)
        if baseline is None:
            raise ValueError("no active baseline version")
        base_policy = baseline["body"]
        candidate_policy = version["body"]
        validation_base = evaluate_policy(base_policy, validation_cases)
        validation_candidate = evaluate_policy(candidate_policy, validation_cases)
        validation_passed = validation_candidate["f1"] > validation_base["f1"]
        holdout_base: dict[str, Any] | None = None
        holdout_candidate: dict[str, Any] | None = None
        holdout_passed = False
        if validation_passed:
            holdout_base = evaluate_policy(base_policy, holdout_cases)
            holdout_candidate = evaluate_policy(candidate_policy, holdout_cases)
            holdout_passed = holdout_candidate["f1"] >= holdout_base["f1"]
        validated = validation_passed and holdout_passed
        status = "validated" if validated else "rejected"
        evidence = {
            "baseline_version": int(baseline["version"]),
            "candidate_version": int(version["version"]),
            "dataset": {
                "validation_hash": dataset_hash(validation_cases),
                "holdout_hash": dataset_hash(holdout_cases),
                "validation_cases": len(validation_cases),
                "holdout_cases": len(holdout_cases),
            },
            "validation": {
                "baseline": validation_base,
                "candidate": validation_candidate,
                "passed": validation_passed,
                "rule": "candidate.f1 > baseline.f1",
            },
            "holdout": {
                "executed": validation_passed,
                "baseline": holdout_base,
                "candidate": holdout_candidate,
                "passed": holdout_passed,
                "rule": "candidate.f1 >= baseline.f1",
            },
            "decision": status,
        }
        self.store.update_version(int(version_id), status, evidence)
        updated = self.store.get_version(int(version_id))
        assert updated is not None
        return {"version": updated, "evidence": evidence}

    def release(self, version_id: int | str) -> dict[str, Any]:
        version = self.store.get_version(int(version_id))
        if version is None:
            raise KeyError(version_id)
        if version["kind"] != self.kind or version["name"] != self.name:
            raise ValueError("version does not belong to this evolution track")
        if version["status"] != "validated":
            raise ValueError("only validated versions can be released")
        return self.store.activate_version(
            self.kind, self.name, int(version["version"])
        )

    def rollback(self) -> dict[str, Any] | None:
        return self.store.rollback(self.kind, self.name)

    def active(self) -> dict[str, Any] | None:
        return self.store.active_version(self.kind, self.name)

    def versions(self) -> list[dict[str, Any]]:
        return self.store.list_versions(self.kind, self.name)


def _has_gain(candidate: dict[str, Any], baseline: dict[str, Any]) -> bool:
    if candidate["f1"] > baseline["f1"]:
        return True
    if candidate["f1"] < baseline["f1"]:
        return False
    return candidate["bad_fix"]["rejected"] > baseline["bad_fix"]["rejected"]


def _not_regressed(candidate: dict[str, Any], baseline: dict[str, Any]) -> bool:
    if candidate["f1"] < baseline["f1"]:
        return False
    return candidate["bad_fix"]["rejected"] >= baseline["bad_fix"]["rejected"]


class ArtifactEvolutionEngine:
    """Version Prompt and Skill artifacts, gate them, then release or roll back.

    The executable review policy of the lite project is rule-based. A Prompt
    can suppress rules; a Skill can add rules and require the verifier to
    re-scan a proposed fix. Both effects are measured in replay.
    """

    def __init__(self, store: Store):
        self.store = store

    def _base_policy(self) -> dict[str, Any]:
        active = self.store.active_version("policy", "review")
        return normalize_policy(active["body"] if active else DEFAULT_POLICY)

    def _base_strategy(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        prompt, _, skills, _ = load_strategy(self.store)
        return normalize_prompt(prompt), [normalize_skill(skill) for skill in skills]

    def _candidate_strategy(
        self, version: dict[str, Any]
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        base_prompt, base_skills = self._base_strategy()
        if version["kind"] == "prompt":
            return normalize_prompt(version["body"]), base_skills
        candidate_skill = normalize_skill(version["body"])
        replaced = False
        skills: list[dict[str, Any]] = []
        for skill in base_skills:
            if skill.get("name") == candidate_skill["name"]:
                skills.append(candidate_skill)
                replaced = True
            else:
                skills.append(skill)
        if not replaced:
            skills.append(candidate_skill)
        return base_prompt, skills

    def ensure_baseline(
        self,
        kind: str,
        name: str,
        body: dict[str, Any] | None = None,
        reason: str = "baseline artifact",
    ) -> dict[str, Any]:
        active = self.store.active_version(kind, name)
        if active is not None:
            return active
        if body is None:
            if kind == "prompt" and name == "worker":
                body = dict(DEFAULT_PROMPT)
            elif kind == "skill":
                match = next((s for s in default_skills() if s["name"] == name), None)
                if match is None:
                    raise ValueError(f"no default skill named {name}")
                body = match
            else:
                raise ValueError(f"baseline body is required for {kind}/{name}")
        normalized = normalize_artifact(kind, body)
        row = self.store.insert_version(kind, name, normalized, reason, status="baseline")
        return self.store.activate_version(kind, name, int(row["version"]))

    def propose(
        self,
        kind: str,
        name: str,
        artifact: dict[str, Any],
        *,
        reason: str,
    ) -> dict[str, Any]:
        if kind not in ("prompt", "skill"):
            raise ValueError("artifacts are prompt or skill")
        body = normalize_artifact(kind, artifact)
        active = self.store.active_version(kind, name)
        if active is not None and active["body"] == body:
            raise ValueError("candidate does not change the active artifact")
        return self.store.insert_version(kind, name, body, reason, status="candidate")

    def evaluate(
        self,
        version_id: int | str,
        validation_cases: list[ReplayCase | dict[str, Any]],
        holdout_cases: list[ReplayCase | dict[str, Any]],
    ) -> dict[str, Any]:
        version = self.store.get_version(int(version_id))
        if version is None:
            raise KeyError(version_id)
        if version["kind"] not in ("prompt", "skill"):
            raise ValueError("only prompt or skill versions can be evaluated here")
        if version["status"] != "candidate":
            raise ValueError("only candidate versions can be evaluated")
        policy = self._base_policy()
        base_prompt, base_skills = self._base_strategy()
        candidate_prompt, candidate_skills = self._candidate_strategy(version)
        validation_base = evaluate_strategy(policy, base_prompt, base_skills, validation_cases)
        validation_candidate = evaluate_strategy(
            policy, candidate_prompt, candidate_skills, validation_cases
        )
        validation_passed = _has_gain(validation_candidate, validation_base)
        holdout_base: dict[str, Any] | None = None
        holdout_candidate: dict[str, Any] | None = None
        holdout_passed = False
        if validation_passed:
            holdout_base = evaluate_strategy(policy, base_prompt, base_skills, holdout_cases)
            holdout_candidate = evaluate_strategy(
                policy, candidate_prompt, candidate_skills, holdout_cases
            )
            holdout_passed = _not_regressed(holdout_candidate, holdout_base)
        validated = validation_passed and holdout_passed
        status = "validated" if validated else "rejected"
        evidence = {
            "baseline_version": None,
            "candidate_version": int(version["version"]),
            "artifact": {"kind": version["kind"], "name": version["name"]},
            "dataset": {
                "validation_hash": dataset_hash(validation_cases),
                "holdout_hash": dataset_hash(holdout_cases),
                "validation_cases": len(validation_cases),
                "holdout_cases": len(holdout_cases),
            },
            "validation": {
                "baseline": validation_base,
                "candidate": validation_candidate,
                "passed": validation_passed,
                "rule": "f1 improves, or f1 is equal and bad fixes rejected increases",
            },
            "holdout": {
                "executed": validation_passed,
                "baseline": holdout_base,
                "candidate": holdout_candidate,
                "passed": holdout_passed,
                "rule": "f1 and bad-fix rejection do not regress",
            },
            "decision": status,
        }
        self.store.update_version(int(version_id), status, evidence)
        updated = self.store.get_version(int(version_id))
        assert updated is not None
        return {"version": updated, "evidence": evidence}

    def release(self, version_id: int | str) -> dict[str, Any]:
        version = self.store.get_version(int(version_id))
        if version is None:
            raise KeyError(version_id)
        if version["kind"] not in ("prompt", "skill"):
            raise ValueError("only prompt or skill versions can be released here")
        if version["status"] != "validated":
            raise ValueError("only validated versions can be released")
        return self.store.activate_version(
            version["kind"], version["name"], int(version["version"])
        )

    def rollback(self, kind: str, name: str) -> dict[str, Any] | None:
        restored = self.store.rollback(kind, name)
        if restored is None:
            self.store.deactivate(kind, name)
        return restored

    def active(self, kind: str, name: str) -> dict[str, Any] | None:
        return self.store.active_version(kind, name)

    def versions(self, kind: str | None = None, name: str | None = None) -> list[dict[str, Any]]:
        return self.store.list_versions(kind, name)


# Backwards-compatible name used by the first lite version and its CLI.
EvolutionEngine = PolicyEvolutionEngine
