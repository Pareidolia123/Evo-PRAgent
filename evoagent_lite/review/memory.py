"""Tenant/repository-scoped layered memory.

- episodic: findings from completed reviews, keyed by rule/path/line
- procedural: aggregated accept/reject feedback per rule

Working memory is the bounded observation window kept in each agent session;
it is not persisted as a separate scope here.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..infrastructure.sqlite_store import Store

TERMS = re.compile(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]+")


def _terms(value: str) -> set[str]:
    return set(TERMS.findall(value.lower()))


class MemoryManager:
    def __init__(self, store: Store):
        self.store = store

    def remember_finding(
        self,
        tenant: str,
        repo: str,
        finding: dict[str, Any],
        run_id: str = "",
    ) -> None:
        rule = str(finding.get("rule", ""))
        path = str(finding.get("path", ""))
        line = int(finding.get("line", 0))
        key = f"finding:{rule}:{path}:{line}"
        content = json.dumps(
            {
                "run_id": run_id,
                "rule": rule,
                "path": path,
                "line": line,
                "severity": finding.get("severity"),
                "message": finding.get("message"),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        tags = f"{rule} {path} {finding.get('severity', '')} {finding.get('source', '')}".strip()
        self.store.upsert_memory(tenant, repo, "episodic", key, content, tags)

    def remember_feedback(self, tenant: str, repo: str, rule: str, accepted: bool) -> None:
        key = f"feedback:{rule}"
        existing = self.store.get_memory(tenant, repo, "procedural", key)
        counts = {"accepted": 0, "rejected": 0}
        if existing:
            try:
                counts.update(json.loads(existing["content"]))
            except json.JSONDecodeError:
                pass
        counts["accepted" if accepted else "rejected"] += 1
        self.store.upsert_memory(
            tenant,
            repo,
            "procedural",
            key,
            json.dumps(counts, sort_keys=True),
            f"feedback {rule}",
        )

    def recall(
        self,
        tenant: str,
        repo: str,
        query: str,
        limit: int = 3,
        scopes: tuple[str, ...] = ("episodic", "procedural"),
    ) -> list[dict[str, Any]]:
        query_terms = _terms(query)
        if not query_terms:
            return []
        rows = self.store.list_memories(tenant, repo, scopes)
        scored: list[tuple[int, str, dict[str, Any]]] = []
        for row in rows:
            haystack = f"{row['tags']} {row['content']}"
            score = len(query_terms & _terms(haystack))
            if score == 0:
                continue
            try:
                content: Any = json.loads(row["content"])
            except json.JSONDecodeError:
                content = row["content"]
            item = {
                "scope": row["scope"],
                "key": row["key"],
                "tags": row["tags"],
                "content": content,
                "score": score,
            }
            scored.append((score, row["updated_at"], item))
        # Higher overlap first; for equal overlap, newer entries first.
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item for _, _, item in scored[: max(0, int(limit))]]
