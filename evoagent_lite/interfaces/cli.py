"""Command line interface for the lite review and evolution demos."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..agents.strategy import ensure_default_artifacts
from ..evolution import (
    ArtifactEvolutionEngine,
    PolicyEvolutionEngine,
    ProposalGenerator,
    holdout_cases,
    validation_cases,
)
from ..infrastructure import ModelError, OpenAICompatibleModel, RuleModel, Store
from ..review import ReviewPipeline
from ..runtime import BudgetPaused, RepoVersionConflict, RunConflict

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DEMO_DIFF = ROOT / "examples" / "demo.diff"


def _build_model(args: argparse.Namespace) -> RuleModel | OpenAICompatibleModel:
    base_url = getattr(args, "llm_base_url", None)
    if not base_url:
        return RuleModel()
    model = getattr(args, "llm_model", None)
    if not model:
        raise ValueError("--llm-model is required with --llm-base-url")
    key_env = getattr(args, "llm_key_env", "OPENAI_API_KEY")
    api_key = os.environ.get(key_env, "")
    if not api_key:
        raise ValueError(f"environment variable {key_env} is not set")
    return OpenAICompatibleModel(base_url, model, api_key)


def _add_model_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--llm-base-url", default=None, help="OpenAI-compatible base URL")
    parser.add_argument("--llm-model", default=None, help="model name for the HTTP client")
    parser.add_argument(
        "--llm-key-env", default="OPENAI_API_KEY", help="environment variable holding the API key"
    )


def _print_report(report: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(report.get("markdown", ""))


@contextmanager
def _temporary_store() -> Iterator[Store]:
    handle = tempfile.NamedTemporaryFile(prefix="evoagent-lite-", suffix=".db", delete=False)
    path = Path(handle.name)
    handle.close()
    try:
        yield Store(path)
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(path) + suffix).unlink()
            except FileNotFoundError:
                pass


def _cmd_review(args: argparse.Namespace) -> int:
    diff_text = Path(args.diff).read_text(encoding="utf-8")
    pipeline = ReviewPipeline(
        Store(args.db),
        model=_build_model(args),
        memory=not args.no_memory,
    )
    report = pipeline.run(
        diff_text,
        budget=args.budget,
        tenant=args.tenant,
        repo=args.repo,
        repo_root=args.repo_root,
        run_id=args.run_id,
    )
    _print_report(report, args.json)
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    pipeline = ReviewPipeline(Store(args.db), model=_build_model(args))
    report = pipeline.resume(args.run_id, extra_budget=args.extra_budget)
    _print_report(report, args.json)
    return 0


def _cmd_runs(args: argparse.Namespace) -> int:
    for run in Store(args.db).list_runs(limit=args.limit):
        print(
            f"{run['id']}\t{run['status']}\t{run['used']}/{run['budget']}\t"
            f"{run['tenant']}/{run['repo']}\t{run['created_at']}"
        )
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    run = Store(args.db).get_run(args.run_id)
    if run is None:
        raise KeyError(f"run {args.run_id} not found")
    if run["status"] == "completed" and run["report_json"]:
        _print_report(json.loads(run["report_json"]), args.json)
    else:
        print(f"run {run['id']} is {run['status']} (used {run['used']} of {run['budget']})")
        print("resume it with `evoagent-lite resume <run_id> --extra-budget N`")
    return 0


def _print_version(version: dict[str, Any], active: dict[str, Any] | None, label: str) -> None:
    marker = "*" if active is not None and version["version"] == active["version"] else " "
    print(
        f"{marker} {label} v{version['version']}\t{version['status']}\t"
        f"{version['reason']}"
    )
    evidence = version.get("evidence")
    if not evidence:
        return
    validation = evidence.get("validation", {})
    holdout = evidence.get("holdout", {})
    print(
        "    validation f1: "
        f"{validation.get('baseline', {}).get('f1')} -> "
        f"{validation.get('candidate', {}).get('f1')} "
        f"({'pass' if validation.get('passed') else 'fail'})"
    )
    if holdout.get("executed"):
        print(
            "    holdout f1: "
            f"{holdout.get('baseline', {}).get('f1')} -> "
            f"{holdout.get('candidate', {}).get('f1')} "
            f"({'pass' if holdout.get('passed') else 'fail'})"
        )
        bad_fix = holdout.get("candidate", {}).get("bad_fix", {})
        if bad_fix.get("cases"):
            print(
                "    holdout bad-fix rejected: "
                f"{bad_fix.get('rejected', 0)}/{bad_fix.get('cases', 0)}"
            )
    else:
        print("    holdout: not executed")


def _cmd_versions(args: argparse.Namespace) -> int:
    store = Store(args.db)
    artifact_engine = ArtifactEvolutionEngine(store)
    versions = artifact_engine.versions(args.kind, args.name)
    versions.sort(key=lambda row: (row["kind"], row["name"], row["version"]))
    if not versions:
        print("no versions yet (run the review, evolve or strategy commands first)")
        return 0
    for version in versions:
        if version["kind"] == "policy":
            active = PolicyEvolutionEngine(store).active()
        else:
            active = artifact_engine.active(version["kind"], version["name"])
        label = f"{version['kind']}/{version['name']}"
        _print_version(version, active, label)
    return 0


def _cmd_rollback(args: argparse.Namespace) -> int:
    store = Store(args.db)
    kind = args.kind
    if kind == "policy":
        restored = PolicyEvolutionEngine(store).rollback()
        name = "review"
    else:
        name = args.name or ("worker" if kind == "prompt" else "core-review")
        restored = ArtifactEvolutionEngine(store).rollback(kind, name)
    if restored is None:
        print(f"no previous active {kind}/{name}; the track is now inactive")
    else:
        print(f"rolled back {kind}/{name} to v{restored['version']} ({restored['status']})")
    return 0


def _run_evolution_demo(store: Store) -> list[dict[str, Any]]:
    validation = validation_cases()
    holdout = holdout_cases()
    engine = PolicyEvolutionEngine(store)
    baseline = engine.ensure_baseline()
    print("== policy evolution gate ==")
    print(
        f"baseline v{baseline['version']}: rules={baseline['body']['rules']} "
        f"min_conf={baseline['body']['min_confidence']}"
    )
    results: list[dict[str, Any]] = []

    auto = engine.propose_from_validation(validation)
    if auto is not None:
        result = engine.evaluate(auto["id"], validation, holdout)
        results.append({"name": "auto", **result})
        evidence = result["evidence"]
        print(
            f"auto candidate v{auto['version']}: rules={auto['body']['rules']} -> "
            f"validation f1 {evidence['validation']['baseline']['f1']} -> "
            f"{evidence['validation']['candidate']['f1']}; "
            + (
                f"holdout f1 {evidence['holdout']['baseline']['f1']} -> "
                f"{evidence['holdout']['candidate']['f1']}; "
                if evidence["holdout"]["executed"]
                else "holdout not executed; "
            )
            + f"decision={evidence['decision']}"
        )

    narrowed = engine.propose(
        add_rules=["SEC003"],
        reason="narrowed: add only the SQL interpolation rule",
    )
    result = engine.evaluate(narrowed["id"], validation, holdout)
    results.append({"name": "narrowed", **result})
    evidence = result["evidence"]
    print(
        f"narrowed candidate v{narrowed['version']}: validation f1 "
        f"{evidence['validation']['baseline']['f1']} -> "
        f"{evidence['validation']['candidate']['f1']}; "
        + (
            f"holdout f1 {evidence['holdout']['baseline']['f1']} -> "
            f"{evidence['holdout']['candidate']['f1']}; "
            if evidence["holdout"]["executed"]
            else "holdout not executed; "
        )
        + f"decision={evidence['decision']}"
    )
    if result["version"]["status"] == "validated":
        released = engine.release(narrowed["id"])
        print(f"released policy v{released['version']} as active")
        restored = engine.rollback()
        if restored is not None:
            print(f"rolled back policy to v{restored['version']}")

    print("== prompt / skill gate ==")
    ensure_default_artifacts(store)
    artifacts = ArtifactEvolutionEngine(store)
    artifacts.ensure_baseline("prompt", "worker")
    for skill in store.active_versions("skill"):
        artifacts.ensure_baseline("skill", skill["name"])
    proposals = ProposalGenerator(artifacts)
    active_policy = engine.active()["body"] if engine.active() else {}
    v11 = next(case for case in validation if case.id.startswith("v11-"))
    v12 = next(case for case in validation if case.id.startswith("v12-"))

    trigger_policy = auto["body"] if auto is not None else active_policy
    prompt_row = proposals.from_case(v11, trigger_policy)
    if prompt_row is None:
        print("prompt/worker: no replay candidate produced from v11")
    else:
        prompt_result = artifacts.evaluate(prompt_row["id"], validation, holdout)
        results.append({"name": "prompt", **prompt_result})
        print(
            f"prompt/worker v{prompt_row['version']}: decision="
            f"{prompt_result['evidence']['decision']} "
            f"(suppress_rules={prompt_row['body']['suppress_rules']})"
        )

    skill_row = proposals.from_case(v12, active_policy)
    skill_result = artifacts.evaluate(skill_row["id"], validation, holdout)
    results.append({"name": "skill", **skill_result})
    bad_fix = skill_result["evidence"]["holdout"].get("candidate", {}).get("bad_fix", {})
    print(
        f"skill/core-review v{skill_row['version']}: decision="
        f"{skill_result['evidence']['decision']} "
        f"holdout bad-fix rejected={bad_fix.get('rejected')}/{bad_fix.get('cases')}"
    )
    if skill_result["version"]["status"] == "validated":
        released_skill = artifacts.release(skill_row["id"])
        print(f"released skill v{released_skill['version']} as active")
        restored_skill = artifacts.rollback("skill", "core-review")
        if restored_skill is not None:
            print(f"rolled back skill to v{restored_skill['version']}")
    return results


def _cmd_evolve(args: argparse.Namespace) -> int:
    if args.db:
        _run_evolution_demo(Store(args.db))
        return 0
    with _temporary_store() as store:
        _run_evolution_demo(store)
    return 0


def _cmd_web(args: argparse.Namespace) -> int:
    from .web import run_web

    return run_web(
        db_path=args.db,
        host=args.host,
        port=args.port,
        demo_diff=args.demo_diff,
    )


def _cmd_demo(args: argparse.Namespace) -> int:
    with _temporary_store() as store:
        pipeline = ReviewPipeline(store)
        diff_text = Path(args.diff).read_text(encoding="utf-8")
        print("== review with a small budget ==")
        try:
            pipeline.run(
                diff_text,
                budget=args.budget,
                tenant="demo",
                repo="evoagent-lite",
                run_id="demo-run",
            )
        except BudgetPaused as exc:
            print(
                f"paused at run {exc.run_id}: used {exc.used} of {exc.budget} model calls "
                "(completed nodes, tool results and the worker session were checkpointed)"
            )
        print("== resume with extra budget ==")
        report = pipeline.resume("demo-run", extra_budget=20)
        used = store.get_run("demo-run")["used"]
        print(f"resumed and completed; used {used} model calls")
        _print_report(report, False)
        print()
        _run_evolution_demo(store)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="evoagent-lite",
        description="A small, dependency-free multi-agent PR review and evolution demo.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    review = sub.add_parser("review", help="review a unified diff")
    review.add_argument("--diff", required=True)
    review.add_argument("--db", default=".evoagent-lite.db")
    review.add_argument("--budget", type=int, default=30, help="max model calls")
    review.add_argument("--tenant", default="default")
    review.add_argument("--repo", default="local")
    review.add_argument("--run-id", default=None)
    review.add_argument("--repo-root", default=None)
    review.add_argument("--no-memory", action="store_true")
    review.add_argument("--json", action="store_true")
    _add_model_args(review)
    review.set_defaults(func=_cmd_review)

    resume = sub.add_parser("resume", help="resume a paused or interrupted run")
    resume.add_argument("run_id")
    resume.add_argument("--db", default=".evoagent-lite.db")
    resume.add_argument("--extra-budget", type=int, default=10)
    resume.add_argument("--json", action="store_true")
    _add_model_args(resume)
    resume.set_defaults(func=_cmd_resume)

    runs = sub.add_parser("runs", help="list runs")
    runs.add_argument("--db", default=".evoagent-lite.db")
    runs.add_argument("--limit", type=int, default=20)
    runs.set_defaults(func=_cmd_runs)

    report = sub.add_parser("report", help="print a stored report")
    report.add_argument("run_id")
    report.add_argument("--db", default=".evoagent-lite.db")
    report.add_argument("--json", action="store_true")
    report.set_defaults(func=_cmd_report)

    versions = sub.add_parser("versions", help="list versions and gate evidence")
    versions.add_argument("--db", default=".evoagent-lite.db")
    versions.add_argument("--kind", choices=["policy", "prompt", "skill"], default=None)
    versions.add_argument("--name", default=None)
    versions.set_defaults(func=_cmd_versions)

    rollback = sub.add_parser("rollback", help="roll back to the previous active version")
    rollback.add_argument("--db", default=".evoagent-lite.db")
    rollback.add_argument("--kind", choices=["policy", "prompt", "skill"], default="policy")
    rollback.add_argument("--name", default=None)
    rollback.set_defaults(func=_cmd_rollback)

    evolve = sub.add_parser("evolve", help="run the validation/holdout gate demo")
    evolve.add_argument("--db", default=None, help="use this database instead of a temporary one")
    evolve.set_defaults(func=_cmd_evolve)

    web = sub.add_parser("web", help="start the local HTML review console")
    web.add_argument("--db", default=".evoagent-lite.db")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--demo-diff", default=None, help="override examples/demo.diff")
    web.set_defaults(func=_cmd_web)

    demo = sub.add_parser("demo", help="run review pause/resume and evolution demos")
    demo.add_argument(
        "--diff",
        default=str(DEFAULT_DEMO_DIFF),
        help="unified diff to review (defaults to examples/demo.diff)",
    )
    demo.add_argument("--budget", type=int, default=3)
    demo.set_defaults(func=_cmd_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except BudgetPaused as exc:
        print(
            f"budget paused at run {exc.run_id}: used {exc.used} of {exc.budget}. "
            f"Resume with: evoagent-lite resume {exc.run_id} --extra-budget 10",
            file=sys.stderr,
        )
        return 2
    except (
        ValueError,
        KeyError,
        RunConflict,
        RepoVersionConflict,
        ModelError,
        sqlite3.Error,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
