"""Deterministic evidence gate applied after the critic."""

from __future__ import annotations

from typing import Any

from ..domain.findings import SEVERITY_RANK, Finding


def _contains_text(value: Any, quote: str) -> bool:
    if isinstance(value, str):
        return quote in value
    if isinstance(value, dict):
        return any(_contains_text(item, quote) for item in value.values())
    if isinstance(value, list):
        return any(_contains_text(item, quote) for item in value)
    return False


class FindingGate:
    def __init__(self, minimum_confidence: float = 0.55, strong_tools: tuple[str, ...] = ("scan_patterns", "read_context")):
        self.minimum_confidence = float(minimum_confidence)
        self.strong_tools = set(strong_tools)

    def apply(
        self,
        candidates: list[dict[str, Any]],
        changed_lines: dict[str, dict[int, str]],
        observations_by_source: dict[str, list[dict[str, Any]]],
    ) -> dict[str, Any]:
        kept: dict[tuple[str, str, int], dict[str, Any]] = {}
        rejected: list[dict[str, Any]] = []

        def reject(candidate: Any, reason: str) -> None:
            rejected.append({"finding": candidate, "reason": reason})

        for raw in candidates:
            try:
                finding = Finding.coerce(raw)
            except (ValueError, TypeError) as exc:
                reject(raw, f"invalid finding: {exc}")
                continue
            if finding.confidence < self.minimum_confidence:
                reject(raw, "confidence below policy floor")
                continue
            if finding.severity not in SEVERITY_RANK:
                reject(raw, "unknown severity")
                continue
            allowed = changed_lines.get(finding.path)
            if allowed is None:
                reject(raw, "path not present in batch")
                continue
            if finding.line not in allowed:
                reject(raw, "line not present in diff")
                continue
            evidence = finding.evidence
            quote = evidence.get("quote")
            if not isinstance(quote, str) or not quote.strip():
                reject(raw, "missing evidence quote")
                continue
            tool = evidence.get("tool")
            observation_index = evidence.get("observation")
            if not isinstance(tool, str) or not isinstance(observation_index, int):
                reject(raw, "evidence must cite tool and observation index")
                continue
            source = finding.source or (raw.get("_source") if isinstance(raw, dict) else "") or ""
            observations = observations_by_source.get(str(source))
            if observations is None:
                reject(raw, "evidence source not found")
                continue
            if observation_index < 0 or observation_index >= len(observations):
                reject(raw, "evidence observation not found")
                continue
            observation = observations[observation_index]
            if observation.get("tool") != tool:
                reject(raw, "evidence tool does not match observation")
                continue
            if not _contains_text(observation.get("result", {}), quote):
                reject(raw, "evidence quote not found in observation")
                continue
            if finding.severity == "high" and tool not in self.strong_tools:
                reject(raw, "high-severity finding lacks strong tool evidence")
                continue

            key = finding.key()
            if key in kept:
                previous = kept[key]
                if finding.confidence > float(previous.get("confidence", 0.0)):
                    reject(previous, "duplicate replaced by higher-confidence finding")
                    kept[key] = finding.to_dict()
                else:
                    reject(raw, "duplicate finding")
                continue
            kept[key] = finding.to_dict()

        findings = sorted(
            kept.values(),
            key=lambda item: (
                -SEVERITY_RANK.get(item.get("severity", "low"), 0),
                item.get("path", ""),
                item.get("line", 0),
                item.get("rule", ""),
            ),
        )
        return {
            "findings": findings,
            "rejected": rejected,
            "stats": {
                "candidates": len(candidates),
                "kept": len(findings),
                "rejected": len(rejected),
            },
        }
