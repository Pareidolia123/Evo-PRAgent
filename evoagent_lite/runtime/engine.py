"""Checkpointed runtime: node-level, session-level and tool-index persistence."""

from __future__ import annotations

import json
from typing import Any, Callable, Optional

from ..infrastructure.sqlite_store import Store
from .tool_index import ToolResultIndex


class BudgetPaused(RuntimeError):
    def __init__(self, run_id: str, used: int, budget: int):
        super().__init__(f"run {run_id} paused: used {used} of {budget} model calls")
        self.run_id = run_id
        self.used = used
        self.budget = budget


class RunConflict(RuntimeError):
    pass


class RepoVersionConflict(RunConflict):
    """The checkout changed relative to the version recorded with the run."""


class StepLimit(RuntimeError):
    pass


class Runtime:
    """Wraps a Store with charge/commit primitives.

    A node marked ``done`` is never re-executed. A node left ``running`` (crash
    or budget pause) is re-entered; agent state is restored from its session
    checkpoint. Tool observations live in an append-only index, so the session
    checkpoint only stores references and a resumed run does not replay tools.
    """

    def __init__(self, store: Store, run_id: str, fault_hook: Optional[Callable[[str, str], None]] = None):
        self.store = store
        self.run_id = run_id
        self.fault_hook = fault_hook
        self.tool_results = ToolResultIndex(store)

    # ------------------------------------------------------------- run info
    def run(self) -> dict[str, Any]:
        row = self.store.get_run(self.run_id)
        if row is None:
            raise KeyError(self.run_id)
        return row

    @property
    def used(self) -> int:
        return int(self.run()["used"])

    @property
    def budget(self) -> int:
        return int(self.run()["budget"])

    def set_status(self, status: str) -> None:
        self.store.set_run_status(self.run_id, status)

    # -------------------------------------------------------------- charging
    def charge(self, amount: int = 1) -> None:
        if not self.store.try_charge(self.run_id, amount):
            row = self.run()
            self.store.set_run_status(self.run_id, "paused_budget")
            raise BudgetPaused(self.run_id, int(row["used"]), int(row["budget"]))

    # ----------------------------------------------------------------- nodes
    def run_node(self, name: str, fn: Callable[[], Any]) -> Any:
        saved = self.store.get_node(self.run_id, name)
        if saved is not None and saved["status"] == "done":
            return _loads(saved["output_json"])
        self.store.put_node(self.run_id, name, "running", None)
        output = fn()
        self.store.put_node(self.run_id, name, "done", output)
        self._fault("node", name)
        return output

    # -------------------------------------------------------------- sessions
    def load_session(self, name: str) -> Optional[dict[str, Any]]:
        return self.store.get_session(self.run_id, name)

    def save_session(self, name: str, state: dict[str, Any]) -> None:
        self.store.put_session(self.run_id, name, state)
        self._fault("session", name)

    # ----------------------------------------------------------- tool index
    def record_tool_result(
        self,
        session: str,
        index: int,
        tool: str,
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> dict[str, Any]:
        return self.tool_results.record(self.run_id, session, index, tool, args, result)

    def tool_result(self, session: str, index: int) -> dict[str, Any] | None:
        return self.tool_results.get(self.run_id, session, index)

    def _fault(self, kind: str, key: str) -> None:
        if self.fault_hook is not None:
            self.fault_hook(kind, key)


def _loads(value: Optional[str]) -> Any:
    return None if value is None else json.loads(value)
