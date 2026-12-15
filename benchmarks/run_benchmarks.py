#!/usr/bin/env python3
"""Reproducible offline benchmarks for EvoAgent-Lite.

The numbers in results/lite_benchmarks.json come from the synthetic replay
cases packed in this repository and the deterministic RuleModel, not from a
real LLM or real GitHub pull requests.  These benchmarks exercise the runtime,
tool grounding and eval mechanics only.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evoagent_lite.agents.worker import BoundedRole  # noqa: E402
from evoagent_lite.context.index import ContextIndex  # noqa: E402
from evoagent_lite.context.manager import ContextManager  # noqa: E402
from evoagent_lite.domain.diff import parse_diff, split_batches  # noqa: E402
from evoagent_lite.domain.rules import DEFAULT_POLICY  # noqa: E402
from evoagent_lite.domain.strategy import normalize_policy  # noqa: E402
from evoagent_lite.evolution.replay import holdout_cases, validation_cases  # noqa: E402
from evoagent_lite.infrastructure.models import RuleModel  # noqa: E402
from evoagent_lite.infrastructure.sqlite_store import Store  # noqa: E402
from evoagent_lite.interfaces.cli import _run_evolution_demo  # noqa: E402
from evoagent_lite.review.pipeline import ReviewConfig, ReviewPipeline  # noqa: E402
from evoagent_lite.review.tools import ReviewTools  # noqa: E402
from evoagent_lite.runtime.engine import Runtime  # noqa: E402


class CountingModel:
    """Wrap a model and count model calls plus estimated input tokens."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.name = inner.name
        self.calls = 0
        self.input_tokens = 0

    def decide(self, role: str, context: dict[str, Any], history: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls += 1
        self.input_tokens += int(context.get("estimated_tokens", 0))
        return self.inner.decide(role, context, history)


class NoisyRuleModel(RuleModel):
    """A rule baseline plus one unsupported finding per worker final."""

    name = "rule-noisy"

    def __init__(self) -> None:
        self.noise = 0

    def _worker(self, context: dict[str, Any], history: list[dict[str, Any]]) -> dict[str, Any]:
        result = super()._worker(context, history)
        files = context.get("diff", {}).get("files", [])
        sample = None
        for file in files:
            shown = file.get("shown") or []
            if shown and not file.get("binary"):
                sample = (file["path"], int(shown[0]["line"]))
                break
        if sample is not None and result.get("action") == "final":
            path, line = sample
            result = dict(result)
            result["findings"] = list(result.get("findings", [])) + [
                {
                    "rule": "NOISE",
                    "path": path,
                    "line": line,
                    "severity": "medium",
                    "message": "unsupported finding injected by the noise baseline",
                    "confidence": 0.8,
                    "evidence": {
                        "observation": 0,
                        "tool": "scan_patterns",
                        "quote": "__unsupported_quote__",
                    },
                }
            ]
            self.noise += 1
        return result


def score(cases: list[Any], predictions: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Rule/path/line matching, with one prediction per expected key at most."""

    tp = fp = fn = 0
    for case in cases:
        expected = {(item["rule"], item["path"], int(item["line"])) for item in case.expected}
        predicted = {
            (item.get("rule"), item.get("path"), int(item.get("line")))
            for item in predictions.get(case.id, [])
        }
        tp += len(expected & predicted)
        fp += len(predicted - expected)
        fn += len(expected - predicted)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": round(precision, 6),
        "recall": round(recall, 6),
        "f1": round(f1, 6),
    }


def single_agent_findings(store: Store, model: Any, case: Any, config: ReviewConfig, run_id: str) -> list[dict[str, Any]]:
    """The ablation baseline: one worker, no Lead/Critic/FindingGate."""

    files = parse_diff(case.diff)
    batches = split_batches(files, config.max_batch_lines)
    policy = normalize_policy(dict(DEFAULT_POLICY))
    store.create_run(
        run_id,
        __import__("hashlib").sha256(case.diff.encode("utf-8")).hexdigest(),
        case.diff,
        100,
        {"model": model.name, "baseline": "single-agent-no-gate", "config": config.to_dict()},
        tenant="bench",
        repo=f"single-{run_id}",
    )
    runtime = Runtime(store, run_id)
    index = ContextIndex(store, run_id)
    context_manager = ContextManager(config.context_chars, config.observation_window, index=index)
    findings: list[dict[str, Any]] = []
    for batch in batches:
        tools = ReviewTools(batch, files, policy, None, context_index=index)
        role = BoundedRole(
            runtime=runtime,
            model=model,
            tools=tools,
            session_name=f"single:{batch.id}",
            role="worker",
            domain="all",
            batch=batch,
            policy=policy,
            objective="Review this pull request for security and correctness defects.",
            memories=[],
            context_manager=context_manager,
            max_steps=config.max_steps,
        )
        output = role.run()
        findings.extend(output.get("findings", []))
    return findings


def benchmark_recovery(tmp: Path) -> dict[str, Any]:
    """Random boundary crashes (node + session checkpoints) vs from-scratch rerun."""

    review_cases = [c for c in validation_cases() + holdout_cases() if not c.fix_diff]
    store = Store(str(tmp / "recovery.db"))
    rng = random.Random(20261215)
    trials = 100
    successes = 0
    repeated_model_calls = 0
    normal_used: list[int] = []
    crash_used: list[int] = []
    normal_calls: list[int] = []
    final_used: list[int] = []
    normal_tokens: list[int] = []
    pre_crash_tokens: list[int] = []
    recovered_tokens: list[int] = []
    scratch_tokens: list[int] = []
    recovered_token_savings: list[float] = []

    for trial in range(trials):
        case = review_cases[trial % len(review_cases)]
        normal_model = CountingModel(RuleModel())
        events: list[tuple[str, str]] = []
        normal_id = f"rec-normal-{trial:03d}"
        review_pipeline = ReviewPipeline(
            store,
            model=normal_model,
            config=ReviewConfig(),
            memory=False,
            fault_hook=lambda kind, name: events.append((kind, name)),
        )
        baseline_report = review_pipeline.run(case.diff, budget=100, run_id=normal_id)

        crash_model = CountingModel(RuleModel())
        crash_id = f"rec-crash-{trial:03d}"
        target = rng.randrange(len(events))
        seen = 0

        def crash_hook(kind: str, name: str) -> None:
            nonlocal seen
            if seen == target:
                raise RuntimeError("simulated process crash")
            seen += 1

        crash_pipeline = ReviewPipeline(
            store,
            model=crash_model,
            config=ReviewConfig(),
            memory=False,
            fault_hook=crash_hook,
        )
        crashed = False
        try:
            crash_pipeline.run(case.diff, budget=100, run_id=crash_id)
        except RuntimeError as exc:
            crashed = "simulated" in str(exc)
        if not crashed:
            raise RuntimeError(f"trial {trial}: fault was not injected")

        pre_used = int(store.get_run(crash_id)["used"])
        pre_tokens = crash_model.input_tokens
        recovered_report = ReviewPipeline(
            store, model=crash_model, config=ReviewConfig(), memory=False
        ).resume(crash_id)
        final_row = store.get_run(crash_id)
        after_used = int(final_row["used"])
        same_report = recovered_report.get("findings") == baseline_report.get("findings")
        success = bool(final_row["status"] == "completed" and same_report and after_used == normal_model.calls)
        successes += int(success)
        repeated_model_calls += after_used - normal_model.calls
        normal_used.append(pre_used)
        crash_used.append(pre_used)
        final_used.append(after_used)
        normal_calls.append(normal_model.calls)
        normal_tokens.append(normal_model.input_tokens)
        pre_crash_tokens.append(pre_tokens)
        recovered_tokens.append(crash_model.input_tokens)
        scratch = pre_tokens + normal_model.input_tokens
        scratch_tokens.append(scratch)
        if scratch:
            recovered_token_savings.append(1.0 - crash_model.input_tokens / scratch)

    return {
        "trials": trials,
        "review_cases": len(review_cases),
        "seed": 20261215,
        "successes": successes,
        "success_rate": round(successes / trials, 6),
        "avg_normal_model_calls": round(statistics.mean(normal_calls), 4),
        "avg_model_calls_before_crash": round(statistics.mean(normal_used), 4),
        "avg_final_used": round(statistics.mean(final_used), 4),
        "avg_repeated_model_calls": round(repeated_model_calls / trials, 4),
        "avg_normal_input_tokens": round(statistics.mean(normal_tokens), 2),
        "avg_crash_prefix_input_tokens": round(statistics.mean(pre_crash_tokens), 2),
        "avg_recovered_total_input_tokens": round(statistics.mean(recovered_tokens), 2),
        "avg_from_scratch_total_input_tokens": round(statistics.mean(scratch_tokens), 2),
        "avg_input_token_reduction_vs_from_scratch": round(statistics.mean(recovered_token_savings), 6),
        "aggregate_input_token_reduction_vs_from_scratch": round(
            1 - sum(recovered_tokens) / sum(scratch_tokens), 6
        ) if sum(scratch_tokens) else 0.0,
        "note": "input tokens are estimated (chars/4) context payloads; crash after node/session persistence",
    }


def benchmark_context(tmp: Path) -> dict[str, Any]:
    """Compare full-diff context with risk-first layered context on large diffs."""

    cases: list[str] = []
    for i in range(8):
        parts = []
        for f in range(3):
            lines = []
            for j in range(80):
                if f == 0 and j == 5:
                    lines.append("+result = eval(user_input)")
                elif f == 1 and j == 15:
                    lines.append('+API_KEY = "sk-demo-1234567890"')
                elif f == 2 and j == 40:
                    lines.append("+    except:")
                else:
                    lines.append(f"+value_{i}_{f}_{j} = {i} + {f} + {j}")
            path = f"bench_{i}_file{f}.py"
            parts.append(
                f"diff --git a/{path} b/{path}\n"
                f"--- a/{path}\n+++ b/{path}\n@@ -1,80 +1,80 @@\n"
                + "\n".join(lines)
            )
        cases.append("\n".join(parts) + "\n")

    full_config = ReviewConfig(max_batch_lines=2000, context_chars=200000, observation_window=100)
    compact_config = ReviewConfig(max_batch_lines=2000, context_chars=6000, observation_window=2)
    store = Store(str(tmp / "context.db"))
    full_tokens = compact_tokens = 0
    full_calls = compact_calls = 0
    same = 0
    index_ok = 0
    for i, diff in enumerate(cases):
        models = {}
        for label, config in (("full", full_config), ("compact", compact_config)):
            model = CountingModel(RuleModel())
            events = []
            pipeline = ReviewPipeline(store, model=model, config=config, memory=False)
            run_id = f"context-{label}-{i}"
            report = pipeline.run(diff, budget=100, run_id=run_id, tenant="bench", repo=f"ctx-{i}-{label}")
            models[label] = model
            if label == "full":
                full_tokens += model.input_tokens
                full_calls += model.calls
                reference = report.get("findings")
            else:
                compact_tokens += model.input_tokens
                compact_calls += model.calls
                if report.get("findings") == reference:
                    same += 1
            if label == "compact":
                index = ContextIndex(store, run_id)
                refs = index.sample_refs(1)
                entry = index.read(refs[0]) if refs else None
                if entry and entry.get("content") and entry.get("digest"):
                    index_ok += 1

    return {
        "cases": len(cases),
        "diff_shape": "3 files x 80 added lines per case",
        "full_config": {
            "context_chars": 200000,
            "observation_window": 100,
            "max_batch_lines": 2000,
        },
        "compact_config": {
            "context_chars": 6000,
            "observation_window": 2,
            "max_batch_lines": 2000,
        },
        "avg_full_input_tokens": round(full_tokens / len(cases), 2),
        "avg_compact_input_tokens": round(compact_tokens / len(cases), 2),
        "avg_model_calls_full": round(full_calls / len(cases), 2),
        "avg_model_calls_compact": round(compact_calls / len(cases), 2),
        "input_token_reduction": round(1 - compact_tokens / full_tokens, 6) if full_tokens else 0.0,
        "same_findings_cases": same,
        "same_findings_rate": round(same / len(cases), 6),
        "context_index_roundtrip_cases": index_ok,
    }


def benchmark_collaboration(tmp: Path) -> dict[str, Any]:
    """Noisy-model ablation: single worker vs multi-agent Critic/FindingGate."""

    cases = [c for c in validation_cases() + holdout_cases() if not c.fix_diff]
    store = Store(str(tmp / "collaboration.db"))
    config = ReviewConfig()
    single_clean: dict[str, list[dict[str, Any]]] = {}
    single_noisy: dict[str, list[dict[str, Any]]] = {}
    multi_noisy: dict[str, list[dict[str, Any]]] = {}
    noise_counts = {"single_injected": 0, "multi_injected": 0, "gate_rejected": 0}
    for i, case in enumerate(cases):
        single_clean[case.id] = single_agent_findings(store, RuleModel(), case, config, f"single-clean-{i}")
        noisy_single = NoisyRuleModel()
        single_noisy[case.id] = single_agent_findings(store, noisy_single, case, config, f"single-noisy-{i}")
        noise_counts["single_injected"] += noisy_single.noise

        noisy_multi = NoisyRuleModel()
        report = ReviewPipeline(store, model=noisy_multi, config=config, memory=False).run(
            case.diff, budget=100, run_id=f"multi-noisy-{i}", tenant="bench", repo=f"multi-{i}"
        )
        multi_noisy[case.id] = report.get("findings", [])
        noise_counts["multi_injected"] += noisy_multi.noise
        noise_counts["gate_rejected"] += sum(
            1 for rejection in report.get("rejections", [])
            if (rejection.get("finding") or {}).get("rule") == "NOISE"
        )

    # Gate stress test: 100 valid and 100 invalid candidates with controlled failures.
    changed: dict[str, dict[int, str]] = {}
    observations = {
        "s1": [
            {
                "tool": "scan_patterns",
                "result": {"hits": [{"quote": f"quote {i}", "path": f"f{i}.py", "line": 1} for i in range(100)]},
            }
        ]
    }
    valid: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for i in range(100):
        path = f"f{i}.py"
        quote = f"quote {i}"
        changed[path] = {1: quote}
        valid.append({
            "rule": "NOISE-VALID", "path": path, "line": 1, "severity": "medium",
            "message": "valid noise candidate", "confidence": 0.8,
            "evidence": {"observation": 0, "tool": "scan_patterns", "quote": quote},
            "source": "s1",
        })
        bad = {
            "rule": "NOISE-BAD", "path": path, "line": 1, "severity": "medium",
            "message": "invalid noise candidate", "confidence": 0.8,
            "evidence": {"observation": 0, "tool": "scan_patterns", "quote": quote},
            "source": "s1",
        }
        kind = ["missing_quote", "path_outside", "line_outside", "low_confidence", "quote_absent"][i % 5]
        if kind == "missing_quote":
            bad["evidence"]["quote"] = ""
        elif kind == "path_outside":
            bad["path"] = "outside.py"
        elif kind == "line_outside":
            bad["line"] = 999
        elif kind == "low_confidence":
            bad["confidence"] = 0.5
        else:
            bad["evidence"]["quote"] = "quote absent from observation"
        invalid.append(bad)

    from evoagent_lite.review.gates import FindingGate

    gate = FindingGate(0.55)
    valid_result = gate.apply(valid, changed, observations)
    invalid_result = gate.apply(invalid, changed, observations)
    return {
        "review_cases": len(cases),
        "single_clean": score(cases, single_clean),
        "single_noisy": score(cases, single_noisy),
        "multi_noisy_with_gate": score(cases, multi_noisy),
        "noise_counts": noise_counts,
        "gate_stress": {
            "valid_candidates": len(valid),
            "valid_kept": valid_result["stats"]["kept"],
            "invalid_candidates": len(invalid),
            "invalid_rejected": invalid_result["stats"]["rejected"],
            "invalid_reasons": sorted({r["reason"] for r in invalid_result["rejected"]}),
        },
        "note": (
            "single-agent baseline = one BoundedRole worker, no Critic/FindingGate; "
            "noisy model injects one unsupported candidate per worker final"
        ),
    }


def benchmark_evolution(tmp: Path) -> dict[str, Any]:
    store = Store(str(tmp / "evolution.db"))
    started = time.perf_counter()
    with contextlib.redirect_stdout(io.StringIO()):
        results = _run_evolution_demo(store)
    elapsed = time.perf_counter() - started
    candidates = []
    for item in results:
        version = item.get("version") or {}
        evidence = item.get("evidence") or {}
        validation = evidence.get("validation") or {}
        holdout = evidence.get("holdout") or {}
        candidates.append({
            "name": item.get("name"),
            "status": version.get("status"),
            "decision": evidence.get("decision"),
            "validation": {
                "baseline_f1": (validation.get("baseline") or {}).get("f1"),
                "candidate_f1": (validation.get("candidate") or {}).get("f1"),
                "passed": validation.get("passed"),
            },
            "holdout": {
                "executed": bool(holdout.get("executed")),
                "baseline_f1": (holdout.get("baseline") or {}).get("f1"),
                "candidate_f1": (holdout.get("candidate") or {}).get("f1"),
                "passed": holdout.get("passed"),
            },
        })
    bad_fix = {}
    for item in results:
        if item.get("name") == "skill":
            holdout = (item.get("evidence") or {}).get("holdout") or {}
            candidate = holdout.get("candidate") or {}
            bad_fix = candidate.get("bad_fix") or bad_fix
    return {
        "validation_cases": len(validation_cases()),
        "holdout_cases": len(holdout_cases()),
        "validation_contains_bad_fix": sum(1 for c in validation_cases() if c.fix_diff),
        "holdout_contains_bad_fix": sum(1 for c in holdout_cases() if c.fix_diff),
        "candidates": candidates,
        "skill_bad_fix_result": bad_fix,
        "one_round_seconds": round(elapsed, 4),
        "note": "local SQLite and synthetic replay cases; decisions are deterministic",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        default=str(ROOT / "results" / "lite_benchmarks.json"),
        help="path for the JSON result file",
    )
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        results = {
            "project": "EvoAgent-Lite",
            "generated_for": "offline reproducibility; synthetic cases and deterministic rule model",
            "recovery": benchmark_recovery(tmp),
            "collaboration": benchmark_collaboration(tmp),
            "context": benchmark_context(tmp),
            "evolution": benchmark_evolution(tmp),
        }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
