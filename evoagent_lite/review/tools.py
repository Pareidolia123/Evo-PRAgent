"""Tools exposed to workers: deterministic scans, targeted reads and index reads."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..context.index import ContextIndex
from ..domain.diff import Batch, FileDiff, added_lines, context_lines
from ..domain.rules import matched_rules


class ToolError(RuntimeError):
    pass


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, tuple[Callable[..., Any], str]] = {}

    def register(self, name: str, fn: Callable[..., Any], description: str) -> None:
        if name in self._tools:
            raise ValueError(f"tool {name} already registered")
        self._tools[name] = (fn, description)

    def catalog(self) -> list[dict[str, str]]:
        return [{"name": name, "description": description} for name, (_, description) in self._tools.items()]

    def invoke(self, name: str, arguments: Any) -> Any:
        if name not in self._tools:
            raise ToolError(f"unknown tool: {name}")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ToolError("tool arguments must be an object")
        fn, _ = self._tools[name]
        try:
            return fn(**arguments)
        except ToolError:
            raise
        except TypeError as exc:
            raise ToolError(f"invalid arguments for {name}: {exc}") from exc


class ReviewTools:
    def __init__(
        self,
        batch: Batch,
        all_files: list[FileDiff],
        policy: dict[str, Any],
        repo_root: str | None = None,
        context_index: ContextIndex | None = None,
    ):
        self.batch = batch
        self.all_files = all_files
        self.policy = policy
        self.repo_root = Path(repo_root) if repo_root else None
        self.context_index = context_index
        self.registry = ToolRegistry()
        self.registry.register("scan_patterns", self.scan_patterns, "Scan added lines with enabled rules")
        self.registry.register("read_context", self.read_context, "Read surrounding lines for a changed line")
        self.registry.register("read_diff", self.read_diff, "Read added lines in a line-number range")
        self.registry.register("list_files", self.list_files, "List files in this batch")
        if context_index is not None:
            self.registry.register(
                "read_ref",
                self.read_ref,
                "Read original content by ref: diff:<path>:<line> or tool:<session>:<index>",
            )

    def catalog(self) -> list[dict[str, str]]:
        return self.registry.catalog()

    def scan_patterns(self, domain: str = "all") -> dict[str, Any]:
        if domain not in ("security", "correctness", "all"):
            raise ToolError("domain must be security, correctness or all")
        enabled = set(self.policy.get("rules", []))
        floor = float(self.policy.get("min_confidence", 0.0))
        hits: list[dict[str, Any]] = []
        files_scanned: list[str] = []
        for file in self.batch.files:
            if file.binary:
                continue
            files_scanned.append(file.path)
            for number, text in added_lines(file):
                for rule in matched_rules(text):
                    if rule.id not in enabled:
                        continue
                    if rule.confidence < floor:
                        continue
                    if domain != "all" and rule.domain != domain:
                        continue
                    hits.append(
                        {
                            "rule": rule.id,
                            "domain": rule.domain,
                            "path": file.path,
                            "line": number,
                            "severity": rule.severity,
                            "confidence": rule.confidence,
                            "message": rule.message,
                            "quote": text,
                        }
                    )
        return {
            "domain": domain,
            "files_scanned": files_scanned,
            "hits": hits,
            "hit_count": len(hits),
        }

    def read_context(self, path: str, line: int, radius: int = 2) -> dict[str, Any]:
        file = next((item for item in self.all_files if item.path == path), None)
        if file is None:
            raise ToolError(f"unknown file: {path}")
        line = int(line)
        radius = max(0, int(radius))
        source = "diff"
        rows: list[dict[str, Any]] = []
        if self.repo_root is not None:
            candidate = self.repo_root / path
            if candidate.is_file():
                text = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
                start = max(0, line - radius - 1)
                end = min(len(text), line + radius)
                rows = [{"line": index + 1, "text": text[index]} for index in range(start, end)]
                source = "repo"
        if not rows:
            rows = [{"line": number, "text": content} for number, content in context_lines(file, line, radius)]
        return {"path": path, "line": line, "radius": radius, "source": source, "lines": rows}

    def read_diff(self, path: str, start: int, end: int) -> dict[str, Any]:
        file = next((item for item in self.all_files if item.path == path), None)
        if file is None:
            raise ToolError(f"unknown file: {path}")
        start, end = int(start), int(end)
        lines = [
            {"line": number, "text": text}
            for number, text in added_lines(file)
            if start <= number <= end
        ]
        return {"path": path, "start": start, "end": end, "lines": lines}

    def read_ref(self, ref: str) -> dict[str, Any]:
        if self.context_index is None:
            raise ToolError("read_ref is unavailable without a context index")
        entry = self.context_index.read(str(ref))
        if entry is None:
            raise ToolError(f"unknown ref: {ref}")
        return entry

    def list_files(self) -> dict[str, Any]:
        return {
            "files": [
                {
                    "path": file.path,
                    "binary": file.binary,
                    "changed_lines": file.changed_count(),
                    "added_lines": file.added_count(),
                }
                for file in self.batch.files
            ]
        }
