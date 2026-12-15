"""Index of original context (diff lines and tool observations) kept for on-demand reads."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ..infrastructure.sqlite_store import Store


class ContextIndex:
    """Stores references such as ``diff:path:line`` and ``tool:session:index``.

    The model context shows summaries and refs; ``read_ref`` fetches the exact
    original content through this index.
    """

    def __init__(self, store: Store, run_id: str) -> None:
        self.store = store
        self.run_id = run_id

    def index_diff_row(self, path: str, line: int, text: str, *, summary: str = "") -> str:
        ref = f"diff:{path}:{line}"
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        self.store.put_context_entry(
            self.run_id,
            ref,
            "diff",
            source="diff",
            path=path,
            line=int(line),
            content=text,
            digest=digest,
            summary=summary,
        )
        return ref

    def index_observation(
        self,
        session: str,
        index: int,
        tool: str,
        args: dict[str, Any],
        result: dict[str, Any],
        *,
        summary: str = "",
    ) -> str:
        ref = f"tool:{session}:{index}"
        digest = hashlib.sha256(
            json.dumps(result, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        self.store.put_context_entry(
            self.run_id,
            ref,
            "tool",
            source=tool,
            summary=summary or tool,
            digest=digest,
        )
        return ref

    def read(self, ref: str) -> dict[str, Any] | None:
        entry = self.store.get_context_entry(self.run_id, ref)
        if entry is None:
            return None
        content = entry.get("content")
        if entry["kind"] == "tool":
            parts = ref.split(":")
            if len(parts) != 3:
                return None
            stored = self.store.get_tool_result(self.run_id, parts[1], int(parts[2]))
            if stored is None:
                return None
            content = json.dumps(stored["result"], ensure_ascii=False, sort_keys=True)
        return {
            "ref": ref,
            "kind": entry["kind"],
            "source": entry["source"],
            "path": entry.get("path"),
            "line": entry.get("line"),
            "content": content,
            "summary": entry.get("summary", ""),
            "digest": entry["digest"],
        }

    def count(self) -> int:
        return self.store.count_context_entries(self.run_id)

    def sample_refs(self, limit: int = 8) -> list[str]:
        return self.store.list_context_refs(self.run_id, limit)
