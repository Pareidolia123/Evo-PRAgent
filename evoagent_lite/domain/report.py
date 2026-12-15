"""Report assembly and rendering."""

from __future__ import annotations

from typing import Any

from .findings import SEVERITY_RANK


def render_markdown(report: dict[str, Any]) -> str:
    summary = report.get("summary", {})
    lines = [
        "# Review report",
        "",
        f"- Findings: {summary.get('total', 0)} "
        f"(high {summary.get('high', 0)}, medium {summary.get('medium', 0)}, low {summary.get('low', 0)})",
        f"- Batches reviewed: {len(report.get('batches', []))}",
        "",
        "| Severity | Rule | Location | Message | Confidence |",
        "| --- | --- | --- | --- | --- |",
    ]
    for finding in report.get("findings", []):
        message = str(finding.get("message", "")).replace("|", "\\|")
        lines.append(
            f"| {finding.get('severity')} | {finding.get('rule')} | "
            f"{finding.get('path')}:{finding.get('line')} | {message} | "
            f"{float(finding.get('confidence', 0.0)):.2f} |"
        )
    if not report.get("findings"):
        lines.append("| - | - | - | No findings | - |")
    return "\n".join(lines) + "\n"


def build_report(
    findings: list[dict[str, Any]],
    batches: list[dict[str, Any]],
    rejections: list[dict[str, Any]],
    policy: dict[str, Any],
    model: str,
    *,
    artifacts: dict[str, Any] | None = None,
    repo_version: dict[str, Any] | None = None,
) -> dict[str, Any]:
    counts = {"high": 0, "medium": 0, "low": 0}
    for finding in findings:
        severity = finding.get("severity", "low")
        counts[severity] = counts.get(severity, 0) + 1
    ordered = sorted(
        findings,
        key=lambda f: (-SEVERITY_RANK.get(f.get("severity", "low"), 0), f.get("path", ""), f.get("line", 0)),
    )
    report: dict[str, Any] = {
        "summary": {"total": len(ordered), **counts},
        "findings": ordered,
        "batches": batches,
        "rejections": rejections,
        "policy": policy,
        "artifacts": artifacts or {},
        "repo_version": repo_version or {},
        "model": model,
    }
    report["markdown"] = render_markdown(report)
    return report
