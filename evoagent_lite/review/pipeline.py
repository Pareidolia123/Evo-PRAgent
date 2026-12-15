"""Review pipeline: Lead -> domain workers -> Critic -> Gate -> merged report."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from ..agents import (
    BoundedRole,
    CriticAgent,
    LeadAgent,
    load_strategy,
    strategy_summary,
    worker_instructions,
)
from ..context.index import ContextIndex
from ..context.manager import ContextManager
from ..domain.diff import Batch, added_line_map, parse_diff, split_batches
from ..domain.report import build_report
from ..domain.rules import DEFAULT_POLICY
from ..domain.strategy import apply_strategy, normalize_policy
from ..infrastructure.models import Model, RuleModel
from ..infrastructure.repo_snapshot import capture_repo_version
from ..infrastructure.sqlite_store import Store
from ..review.gates import FindingGate
from ..review.memory import MemoryManager
from ..review.tools import ReviewTools
from ..runtime.engine import RepoVersionConflict, RunConflict, Runtime

DEFAULT_OBJECTIVE = "Review this pull request for security and correctness defects."


@dataclass(frozen=True)
class ReviewConfig:
    max_batch_lines: int = 120
    context_chars: int = 6000
    observation_window: int = 2
    max_steps: int = 4

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "ReviewConfig":
        return cls(
            max_batch_lines=int(value.get("max_batch_lines", 120)),
            context_chars=int(value.get("context_chars", 6000)),
            observation_window=int(value.get("observation_window", 2)),
            max_steps=int(value.get("max_steps", 4)),
        )


class ReviewPipeline:
    def __init__(
        self,
        store: Store,
        model: Optional[Model] = None,
        config: Optional[ReviewConfig] = None,
        memory: bool = True,
        fault_hook: Optional[Callable[[str, str], None]] = None,
        objective: str = DEFAULT_OBJECTIVE,
    ):
        self.store = store
        self.model: Model = model or RuleModel()
        self.config = config or ReviewConfig()
        self.memory_enabled = memory
        self.fault_hook = fault_hook
        self.objective = objective

    # ------------------------------------------------------------------ API
    def run(
        self,
        diff_text: str,
        *,
        budget: int,
        tenant: str = "default",
        repo: str = "local",
        repo_root: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        if not diff_text.strip():
            raise ValueError("diff is empty")
        if int(budget) < 0:
            raise ValueError("budget must be non-negative")
        files = parse_diff(diff_text)
        if not files:
            raise ValueError("no file headers found in diff")
        run_id = run_id or uuid.uuid4().hex[:12]

        active = self.store.active_version("policy", "review")
        if active is not None:
            base_policy = normalize_policy(active["body"])
            policy_version: int | None = int(active["version"])
        else:
            base_policy = normalize_policy(dict(DEFAULT_POLICY))
            policy_version = None
        policy = {
            "rules": sorted(set(base_policy["rules"])),
            "min_confidence": float(base_policy["min_confidence"]),
            "version": policy_version,
        }
        prompt, prompt_row, skills, skill_rows = load_strategy(self.store)
        strategy = {
            "prompt": prompt,
            "prompt_version": int(prompt_row["version"]) if prompt_row else None,
            "prompt_version_id": prompt_row["id"] if prompt_row else None,
            "skills": [
                {
                    "name": skill["name"],
                    "version": int(row["version"]) if row else None,
                    "version_id": row["id"] if row else None,
                    "body": skill,
                }
                for skill, row in zip(
                    skills,
                    skill_rows if len(skill_rows) == len(skills) else [None] * len(skills),
                )
            ],
        }
        repo_version = capture_repo_version(
            str(Path(repo_root).resolve()) if repo_root else None,
            diff_text,
            [file.path for file in files],
        )
        meta = {
            "model": self.model.name,
            "config": self.config.to_dict(),
            "policy": policy,
            "policy_version": policy_version,
            "strategy": strategy,
            "strategy_summary": strategy_summary(prompt, prompt_row, skills, skill_rows),
            "repo_version": repo_version,
            "tenant": tenant,
            "repo": repo,
            "repo_root": str(Path(repo_root).resolve()) if repo_root else None,
            "memory": self.memory_enabled,
            "objective": self.objective,
        }
        input_hash = hashlib.sha256(diff_text.encode("utf-8")).hexdigest()
        try:
            self.store.create_run(
                run_id,
                input_hash,
                diff_text,
                int(budget),
                meta,
                tenant=tenant,
                repo=repo,
                repo_version=repo_version,
            )
        except sqlite3.IntegrityError as exc:
            raise RunConflict(f"run {run_id} already exists") from exc
        return self._execute(run_id)

    def resume(self, run_id: str, extra_budget: int = 0) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        if run["status"] == "completed":
            return json.loads(run["report_json"])
        if int(extra_budget) < 0:
            raise ValueError("extra budget must be non-negative")
        if int(extra_budget) > 0:
            self.store.add_budget(run_id, int(extra_budget))
        return self._execute(run_id)

    # ------------------------------------------------------------ execution
    def _execute(self, run_id: str) -> dict[str, Any]:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        if run["status"] == "completed":
            return json.loads(run["report_json"])
        meta = json.loads(run["meta_json"])
        if meta["model"] != self.model.name:
            raise RunConflict(
                f"run {run_id} was created with model {meta['model']!r}, not {self.model.name!r}"
            )
        config = ReviewConfig.from_dict(meta["config"])
        base_policy = meta["policy"]
        policy_version = meta.get("policy_version")
        strategy = meta.get("strategy") or {
            "prompt": None,
            "skills": [],
            "prompt_version": None,
            "prompt_version_id": None,
        }
        prompt = strategy.get("prompt")
        skills = [item["body"] for item in strategy.get("skills", [])]
        effective_policy = apply_strategy(base_policy, prompt, skills)
        base_effective = {
            "rules": effective_policy["rules"],
            "min_confidence": effective_policy["min_confidence"],
            "version": policy_version,
            "base_rules": sorted(set(base_policy.get("rules", []))),
            "strategy_version": {
                "prompt": strategy.get("prompt_version"),
                "skills": [
                    {"name": item.get("name"), "version": item.get("version")}
                    for item in strategy.get("skills", [])
                ],
            },
        }
        tenant = meta["tenant"]
        repo = meta["repo"]
        objective = meta["objective"]

        files = parse_diff(run["input_diff"])
        current_version = capture_repo_version(
            meta.get("repo_root"), run["input_diff"], [file.path for file in files]
        )
        recorded_version = json.loads(run.get("repo_version_json") or "{}") or meta.get(
            "repo_version", {}
        )
        if recorded_version and recorded_version.get("digest") != current_version.get("digest"):
            raise RepoVersionConflict(
                "repository version changed since the run started "
                f"(recorded {recorded_version.get('kind')}:{recorded_version.get('revision')}, "
                f"current {current_version.get('kind')}:{current_version.get('revision')})"
            )

        self.store.set_run_status(run_id, "running")
        batches = split_batches(files, config.max_batch_lines)
        runtime = Runtime(self.store, run_id, self.fault_hook)
        context_index = ContextIndex(self.store, run_id)
        context_manager = ContextManager(
            config.context_chars, config.observation_window, index=context_index
        )
        memory = MemoryManager(self.store)
        instructions = worker_instructions(prompt, skills) if prompt is not None else ""

        def plan_node() -> dict[str, Any]:
            agent = LeadAgent(
                runtime=runtime,
                model=self.model,
                context_manager=context_manager,
                objective=objective,
                policy=effective_policy,
            )
            return {"delegations": agent.plan(files)}

        plan = runtime.run_node("plan", plan_node)
        batch_plan = [
            {
                "id": batch.id,
                "paths": list(batch.paths),
                "changed_lines": batch.changed_lines,
                "added_lines": batch.added_count,
            }
            for batch in batches
        ]
        runtime.run_node("batches", lambda: {"batches": batch_plan})
        delegations = plan.get("delegations", [])

        critic_outputs: list[dict[str, Any]] = []
        gate_outputs: list[dict[str, Any]] = []
        for batch in batches:
            worker_outputs: dict[str, dict[str, Any]] = {}
            for delegation in delegations:
                worker = delegation["worker"]
                wanted = set(delegation.get("files", []))
                subset = tuple(file for file in batch.files if file.path in wanted)
                if not subset or all(file.binary for file in subset):
                    continue
                worker_batch = Batch(id=batch.id, files=subset)
                node_name = f"{batch.id}:{worker}"

                def worker_node(
                    worker: str = worker,
                    worker_batch: Batch = worker_batch,
                    node_name: str = node_name,
                ) -> dict[str, Any]:
                    tools = ReviewTools(
                        worker_batch,
                        files,
                        effective_policy,
                        meta.get("repo_root"),
                        context_index=context_index,
                    )
                    memories = (
                        memory.recall(
                            tenant,
                            repo,
                            " ".join(worker_batch.paths) + " " + worker,
                            limit=3,
                        )
                        if meta.get("memory")
                        else []
                    )
                    role = BoundedRole(
                        runtime=runtime,
                        model=self.model,
                        tools=tools,
                        session_name=node_name,
                        role="worker",
                        domain=worker,
                        batch=worker_batch,
                        policy=effective_policy,
                        objective=objective,
                        memories=memories,
                        context_manager=context_manager,
                        max_steps=config.max_steps,
                        instructions=instructions,
                    )
                    return role.run()

                worker_outputs[worker] = runtime.run_node(node_name, worker_node)

            candidates: list[dict[str, Any]] = []
            for worker, output in worker_outputs.items():
                for finding in output.get("findings", []):
                    candidate = dict(finding)
                    candidate["_source"] = worker
                    candidates.append(candidate)

            def critic_node() -> dict[str, Any]:
                agent = CriticAgent(
                    runtime=runtime,
                    model=self.model,
                    context_manager=context_manager,
                    policy=effective_policy,
                )
                kept, stats = agent.review(batch, candidates)
                decisions = stats["decisions"]
                dropped = [
                    {
                        "finding": candidates[decision["index"]],
                        "reason": decision["reason"],
                    }
                    for decision in decisions
                    if decision["verdict"] == "drop"
                ]
                return {"kept": kept, "decisions": decisions, "dropped": dropped}

            critic_out = runtime.run_node(f"{batch.id}:critic", critic_node)

            def gate_node() -> dict[str, Any]:
                gate = FindingGate(
                    minimum_confidence=float(effective_policy.get("min_confidence", 0.55))
                )
                changed = added_line_map(batch.files)
                observations = {
                    worker: output.get("observations", [])
                    for worker, output in worker_outputs.items()
                }
                return gate.apply(critic_out["kept"], changed, observations)

            gate_out = runtime.run_node(f"{batch.id}:gate", gate_node)
            critic_outputs.append(critic_out)
            gate_outputs.append(gate_out)

        def merge_node() -> dict[str, Any]:
            merged: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
            rejections: list[dict[str, Any]] = []
            for batch, critic_out, gate_out in zip(batches, critic_outputs, gate_outputs):
                for drop in critic_out.get("dropped", []):
                    rejections.append(
                        {
                            "stage": "critic",
                            "batch": batch.id,
                            "finding": drop["finding"],
                            "reason": drop["reason"],
                        }
                    )
                for rejection in gate_out.get("rejected", []):
                    rejections.append(
                        {
                            "stage": "gate",
                            "batch": batch.id,
                            "finding": rejection["finding"],
                            "reason": rejection["reason"],
                        }
                    )
                for finding in gate_out.get("findings", []):
                    key = (finding.get("rule"), finding.get("path"), finding.get("line"))
                    existing = merged.get(key)
                    if existing is None or float(finding.get("confidence", 0)) > float(
                        existing.get("confidence", 0)
                    ):
                        if existing is not None:
                            rejections.append(
                                {
                                    "stage": "merge",
                                    "batch": batch.id,
                                    "finding": existing,
                                    "reason": "duplicate replaced by higher-confidence finding",
                                }
                            )
                        merged[key] = finding
                    else:
                        rejections.append(
                            {
                                "stage": "merge",
                                "batch": batch.id,
                                "finding": finding,
                                "reason": "duplicate finding",
                            }
                        )
            return build_report(
                list(merged.values()),
                batch_plan,
                rejections,
                base_effective,
                self.model.name,
                artifacts=meta.get("strategy_summary", {}),
                repo_version=recorded_version or current_version,
            )

        report = runtime.run_node("merge", merge_node)

        if meta.get("memory"):
            def memory_node() -> dict[str, Any]:
                remembered = 0
                for finding in report.get("findings", []):
                    memory.remember_finding(tenant, repo, finding, run_id=run_id)
                    remembered += 1
                return {"remembered": remembered}

            runtime.run_node("memory", memory_node)

        self.store.finish_run(run_id, "completed", report)
        return report
