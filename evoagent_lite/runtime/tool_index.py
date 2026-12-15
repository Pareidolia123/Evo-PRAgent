"""Durable index of tool results, addressed by (run, session, observation index)."""

from __future__ import annotations

from typing import Any

from ..infrastructure.sqlite_store import Store


class ToolResultIndex:
    def __init__(self, store: Store) -> None:
        self.store = store

    def record(
        self,
        run_id: str,
        session: str,
        index: int,
        tool: str,
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> dict[str, Any]:
        digest = self.store.put_tool_result(run_id, session, index, tool, args, result)
        return {
            "index": int(index),
            "tool": tool,
            "args": args,
            "ref": f"tool:{session}:{index}",
            "digest": digest,
        }

    def get(self, run_id: str, session: str, index: int) -> dict[str, Any] | None:
        return self.store.get_tool_result(run_id, session, index)

    def list(self, run_id: str) -> list[dict[str, Any]]:
        return self.store.list_tool_results(run_id)
