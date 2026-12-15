"""Layered, risk-first context views with observation windows and an original index."""

from __future__ import annotations

import json
from typing import Any, Iterable, Sequence

from ..domain.diff import Batch, FileDiff, added_lines
from ..domain.findings import SEVERITY_RANK
from ..domain.rules import matched_rules, risk
from .index import ContextIndex


def estimate_tokens(value: Any) -> int:
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return max(1, len(value) // 4)


class ContextManager:
    def __init__(
        self,
        max_chars: int = 6000,
        observation_window: int = 2,
        index: ContextIndex | None = None,
    ):
        self.max_chars = max(200, int(max_chars))
        self.observation_window = max(1, int(observation_window))
        self.index = index

    # ------------------------------------------------------------ diff view
    def diff_view(self, batch: Batch, policy: dict[str, Any] | None = None) -> dict[str, Any]:
        del policy  # risk is scored against the full rule set; policy controls scans/ gates
        files: list[dict[str, Any]] = []
        entries: list[dict[str, Any]] = []
        for file_index, file in enumerate(batch.files):
            if file.binary:
                files.append({"path": file.path, "binary": True, "changed_lines": 0, "rows": []})
                continue
            rows = [
                {"line": number, "text": text, "risk": risk(text)}
                for number, text in added_lines(file)
            ]
            for row in rows:
                ref = None
                if self.index is not None:
                    ref = self.index.index_diff_row(file.path, row["line"], row["text"])
                    row["ref"] = ref
            files.append(
                {
                    "path": file.path,
                    "binary": False,
                    "changed_lines": len(rows),
                    "rows": rows,
                }
            )
            for row in rows:
                entries.append({"file_index": file_index, **row})

        budget = int(self.max_chars * 0.6)
        all_cost = self._all_cost(files)
        selected: set[int] = set()
        truncated = all_cost > budget
        if truncated:
            ranked = sorted(
                range(len(entries)),
                key=lambda i: (
                    -entries[i]["risk"][0],
                    -entries[i]["risk"][1],
                    entries[i]["text"],
                ),
            )
            spent = 0
            for i in ranked:
                cost = len(entries[i]["text"]) + 16
                if cost + spent > budget and selected:
                    continue
                selected.add(i)
                spent += cost
        else:
            selected = set(range(len(entries)))

        text_lines: list[str] = []
        omitted_total = 0
        view_files: list[dict[str, Any]] = []
        per_file_entries: dict[int, list[tuple[int, dict[str, Any]]]] = {}
        for index, entry in enumerate(entries):
            per_file_entries.setdefault(entry["file_index"], []).append((index, entry))

        for file_index, file in enumerate(files):
            if file["binary"]:
                text_lines.append(f"file {file['path']} (binary, not reviewable)")
                view_files.append(
                    {"path": file["path"], "binary": True, "changed_lines": 0, "shown": [], "omitted": []}
                )
                continue
            rows = file["rows"]
            chosen = [
                row
                for index, row in per_file_entries.get(file_index, [])
                if index in selected
            ]
            chosen_numbers = {row["line"] for row in chosen}
            omitted = self._ranges([row["line"] for row in rows if row["line"] not in chosen_numbers])
            omitted_total += sum(end - start + 1 for start, end in omitted)
            text_lines.append(f"file {file['path']} ({len(rows)} changed lines)")
            for row in chosen:
                marks = self._marks(row["text"])
                text_lines.append(f"  L{row['line']} {marks} {row['text']}")
            if omitted:
                for start, end in omitted:
                    text_lines.append(f"  ... omitted lines {start}-{end}; use read_diff or read_ref")
            if not rows:
                text_lines.append("  (no added lines)")
            view_files.append(
                {
                    "path": file["path"],
                    "binary": False,
                    "changed_lines": len(rows),
                    "shown": [
                        {
                            "line": row["line"],
                            "text": row["text"],
                            "risk": row["risk"][0],
                            "confidence": row["risk"][1],
                            "ref": row.get("ref"),
                        }
                        for row in chosen
                    ],
                    "omitted": omitted,
                }
            )
        text = "\n".join(text_lines)
        return {
            "text": text,
            "files": view_files,
            "truncated": truncated,
            "omitted_lines": omitted_total,
            "estimated_tokens": estimate_tokens(text),
        }

    @staticmethod
    def _marks(text: str) -> str:
        hits = matched_rules(text)
        if not hits:
            return "[ ]"
        best = max(SEVERITY_RANK.get(rule.severity, 0) for rule in hits)
        return ["[ ]", "[low]", "[med]", "[HI]"][min(best, 3)]

    @staticmethod
    def _ranges(numbers: Sequence[int]) -> list[list[int]]:
        if not numbers:
            return []
        ordered = sorted(set(numbers))
        ranges: list[list[int]] = [[ordered[0], ordered[0]]]
        for number in ordered[1:]:
            if number == ranges[-1][1] + 1:
                ranges[-1][1] = number
            else:
                ranges.append([number, number])
        return ranges

    @staticmethod
    def _all_cost(files: list[dict[str, Any]]) -> int:
        total = 0
        for file in files:
            if file["binary"]:
                continue
            total += len(file["path"]) + 32
            for row in file["rows"]:
                total += len(row["text"]) + 16
        return total

    # --------------------------------------------------------- observations
    def compact_observations(
        self, observations: Iterable[dict[str, Any]], *, session: str = "default"
    ) -> list[dict[str, Any]]:
        items = list(observations)
        for item in items:
            if self.index is not None and item.get("result") is not None:
                summary = self._summary(item.get("tool", ""), item.get("result", {}))
                item["_indexed_summary"] = summary
                item["ref"] = self.index.index_observation(
                    session,
                    int(item.get("index") or 0),
                    str(item.get("tool", "")),
                    dict(item.get("args") or {}),
                    item.get("result", {}),
                    summary=json.dumps(summary, ensure_ascii=False),
                )
            elif item.get("ref") is None:
                item["ref"] = f"tool:{session}:{item.get('index')}"
        if len(items) <= self.observation_window:
            return [self._render_observation(item, full=True) for item in items]
        cut = len(items) - self.observation_window
        return [
            self._render_observation(item, full=index >= cut)
            for index, item in enumerate(items)
        ]

    def _render_observation(self, item: dict[str, Any], full: bool) -> dict[str, Any]:
        base = {
            "index": item.get("index"),
            "tool": item.get("tool"),
            "args": item.get("args", {}),
            "ref": item.get("ref") or f"tool:default:{item.get('index')}",
        }
        result = item.get("result", {})
        if not full:
            base.update(
                {
                    "omitted": True,
                    "summary": item.get("_indexed_summary")
                    or self._summary(item.get("tool", ""), result),
                }
            )
            return base
        encoded = json.dumps(result, ensure_ascii=False, sort_keys=True)
        if len(encoded) > 2000:
            base.update(
                {
                    "truncated": True,
                    "result_chars": len(encoded),
                    "preview": encoded[:1200],
                }
            )
        else:
            base["result"] = result
        return base

    @staticmethod
    def _summary(tool: str, result: Any) -> dict[str, Any]:
        if not isinstance(result, dict):
            return {"type": type(result).__name__}
        if tool == "scan_patterns":
            hits = result.get("hits", [])
            return {
                "domain": result.get("domain"),
                "files_scanned": len(result.get("files_scanned", [])),
                "hit_count": result.get("hit_count", 0),
                "rules": sorted({hit.get("rule") for hit in hits if hit.get("rule")}),
                "hits": hits,
            }
        if tool in ("read_context", "read_diff"):
            return {
                "path": result.get("path"),
                "lines": len(result.get("lines", [])),
                "source": result.get("source"),
            }
        if tool == "read_ref":
            return {"ref": result.get("ref"), "kind": result.get("kind")}
        if tool == "list_files":
            return {"files": len(result.get("files", []))}
        return {"keys": sorted(result.keys())[:8]}

    # ------------------------------------------------------------- builders
    def build(
        self,
        *,
        role: str,
        domain: str | None,
        batch: Batch,
        policy: dict[str, Any],
        observations: Iterable[dict[str, Any]],
        memories: Iterable[dict[str, Any]],
        objective: str,
        tools: Sequence[dict[str, str]],
        instructions: str,
        extra: dict[str, Any] | None = None,
        session: str = "default",
    ) -> dict[str, Any]:
        compact = self.compact_observations(observations, session=session)
        diff = self.diff_view(batch, policy)
        context = self.layered_view(batch, compact)

        payload: dict[str, Any] = {
            "role": role,
            "domain": domain,
            "instructions": instructions,
            "objective": objective,
            "batch_id": batch.id,
            "context": context,
            "diff": diff,
            "observations": compact,
            "memories": list(memories),
            "tools": list(tools),
            "policy": policy,
        }
        if extra:
            payload.update(extra)
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    def layered_view(self, batch: Batch, compact: list[dict[str, Any]]) -> dict[str, Any]:
        """Build the layered code/evidence view shown to the worker.

        High/medium risk code is pinned first. Only a short low-risk preview is
        included; the rest is represented by counts and original-index refs.
        """
        budget = int(self.max_chars * 0.6)
        pinned: list[dict[str, Any]] = []
        low_preview_candidates: list[dict[str, Any]] = []
        low_total = 0
        high_total = 0
        spent = 0
        for file in batch.files:
            if file.binary:
                continue
            for line, text in added_lines(file):
                rank, confidence = risk(text)
                ref = None
                if self.index is not None:
                    ref = self.index.index_diff_row(file.path, line, text)
                row = {
                    "path": file.path,
                    "line": line,
                    "text": text,
                    "risk": rank,
                    "confidence": confidence,
                    "ref": ref,
                }
                if rank >= 2:
                    high_total += 1
                    cost = len(text) + len(file.path) + 24
                    if not pinned or spent + cost <= budget:
                        pinned.append(row)
                        spent += cost
                else:
                    low_total += 1
                    low_preview_candidates.append(row)
        low_preview = low_preview_candidates[-3:]
        summarized_low = max(0, low_total - len(low_preview))

        evidence: list[dict[str, Any]] = []
        recent = compact[-self.observation_window :]
        early = compact[: max(0, len(compact) - self.observation_window)]
        for item in compact:
            summary = item.get("summary") or self._summary(
                str(item.get("tool", "")), item.get("result", {})
            )
            if isinstance(summary, dict) and int(summary.get("hit_count", 0) or 0) > 0:
                evidence.append(
                    {
                        "index": item.get("index"),
                        "tool": item.get("tool"),
                        "ref": item.get("ref"),
                        "summary": summary,
                    }
                )
        context = {
            "pinned_code": pinned,
            "key_evidence": evidence[:4],
            "recent_tool_results": recent,
            "early_process_summary": early,
            "low_risk_diff_summary": {
                "preview": low_preview,
                "summarized_lines": summarized_low,
                "read_with": "read_ref",
                "ref_pattern": "diff:<path>:<line>",
            },
            "diff_stats": {
                "high_risk_lines": high_total,
                "low_risk_lines": low_total,
                "pinned_lines": len(pinned),
                "omitted_high_risk_lines": max(0, high_total - len(pinned)),
            },
            "context_index": {
                "ref_count": self.index.count() if self.index is not None else 0,
                "sample_refs": self.index.sample_refs(8) if self.index is not None else [],
                "read_tool": "read_ref",
            },
        }
        return context

    def critic_context(
        self,
        batch: Batch,
        candidates: list[dict[str, Any]],
        policy: dict[str, Any],
    ) -> dict[str, Any]:
        changed = {
            file.path: sorted(line for line, _ in added_lines(file))
            for file in batch.files
            if not file.binary
        }
        findings = []
        for candidate in candidates:
            findings.append(
                {
                    "rule": candidate.get("rule"),
                    "path": candidate.get("path"),
                    "line": candidate.get("line"),
                    "severity": candidate.get("severity"),
                    "message": candidate.get("message"),
                    "confidence": candidate.get("confidence"),
                    "evidence": candidate.get("evidence"),
                    "source": candidate.get("_source") or candidate.get("source") or "",
                }
            )
        payload = {
            "role": "critic",
            "instructions": (
                "Independently keep or drop each finding. Keep only findings whose evidence "
                "quote is present in the diff and whose severity/confidence are justified."
            ),
            "batch_id": batch.id,
            "diff": self.diff_view(batch, policy),
            "findings": findings,
            "changed_lines": changed,
            "policy": policy,
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    def lead_context(
        self,
        files: Sequence[FileDiff],
        objective: str,
        policy: dict[str, Any],
    ) -> dict[str, Any]:
        payload = {
            "role": "lead",
            "instructions": (
                "Assign changed files to two workers: security and correctness. "
                "Return a final action with delegations."
            ),
            "objective": objective,
            "files": [
                {
                    "path": file.path,
                    "binary": file.binary,
                    "changed_lines": file.changed_count(),
                    "added_lines": file.added_count(),
                    "risky_lines": sum(1 for _, text in added_lines(file) if risk(text)[0] > 0),
                }
                for file in files
            ],
            "policy": policy,
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload
