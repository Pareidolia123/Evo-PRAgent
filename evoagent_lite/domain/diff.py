"""Unified-diff parsing and lossless batching.

Batching never splits a hunk and never drops one: every hunk lands in exactly
one batch. Hunks larger than the batch limit get a batch of their own.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Iterable


@dataclass(frozen=True)
class Hunk:
    old_start: int
    old_len: int
    new_start: int
    new_len: int
    lines: tuple[str, ...]

    def render(self) -> list[str]:
        return [f"@@ -{self.old_start},{self.old_len} +{self.new_start},{self.new_len} @@", *self.lines]

    def changed_lines(self) -> int:
        return sum(1 for line in self.lines if line[:1] in ("+", "-"))


@dataclass(frozen=True)
class FileDiff:
    path: str
    header: str
    hunks: tuple[Hunk, ...] = ()
    binary: bool = False

    def render(self, hunks: tuple[Hunk, ...] | None = None) -> str:
        chosen = self.hunks if hunks is None else hunks
        parts = [self.header.rstrip("\n")]
        for hunk in chosen:
            parts.extend(hunk.render())
        return "\n".join(parts) + "\n"

    def added_lines(self) -> list[tuple[int, str]]:
        return added_lines(self)

    def added_count(self) -> int:
        return len(self.added_lines())

    def changed_count(self) -> int:
        return sum(hunk.changed_lines() for hunk in self.hunks)


@dataclass(frozen=True)
class Batch:
    id: str
    files: tuple[FileDiff, ...]

    def render(self) -> str:
        return "\n".join(f.render() for f in self.files)

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(f.path for f in self.files)

    @property
    def changed_lines(self) -> int:
        return sum(f.changed_count() for f in self.files)

    @property
    def added_count(self) -> int:
        return sum(f.added_count() for f in self.files)


def _header(line: str) -> tuple[str, str | None, str | None]:
    """Split 'diff --git a/x b/y' into (raw, old path, new path)."""
    parts = line.split()
    if len(parts) < 4:
        return line, None, None
    return line, parts[2][2:] if parts[2].startswith("a/") else parts[2], parts[3][2:] if parts[3].startswith("b/") else parts[3]


def _clean_path(value: str) -> str:
    value = value.split("\t", 1)[0].strip()
    if value.startswith(("a/", "b/")):
        return value[2:]
    return value


def _parse_range(value: str) -> tuple[int, int]:
    if "," in value:
        start, length = value.split(",", 1)
        return int(start), int(length)
    return int(value), 1


def parse_diff(text: str) -> list[FileDiff]:
    """Parse a unified diff. Headers and hunk bodies are kept verbatim."""
    lines = text.splitlines()
    files: list[FileDiff] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if not line.startswith("diff --git "):
            index += 1
            continue
        start = index
        raw_header = line
        _, old_path, new_path = _header(line)
        index += 1
        header_lines = [raw_header]
        binary = False
        while index < len(lines) and not lines[index].startswith("@@") and not lines[index].startswith("diff --git "):
            current = lines[index]
            header_lines.append(current)
            if current.startswith("--- "):
                candidate = _clean_path(current[4:])
                if candidate != "/dev/null":
                    old_path = old_path or candidate
            elif current.startswith("+++ "):
                candidate = _clean_path(current[4:])
                if candidate != "/dev/null":
                    new_path = candidate
            elif current.startswith("Binary files ") or current.startswith("GIT binary patch"):
                binary = True
            index += 1

        hunks: list[Hunk] = []
        while index < len(lines) and lines[index].startswith("@@") and not lines[index].startswith("diff --git "):
            header = lines[index]
            index += 1
            try:
                ranges = header.split("@@", 2)[1].strip().split()
                old_start, old_len = _parse_range(ranges[0].lstrip("-"))
                new_start, new_len = _parse_range(ranges[1].lstrip("+"))
            except (IndexError, ValueError) as exc:
                raise ValueError(f"malformed hunk header: {header}") from exc
            body: list[str] = []
            while index < len(lines) and not lines[index].startswith("@@") and not lines[index].startswith("diff --git "):
                body.append(lines[index])
                index += 1
            hunks.append(Hunk(old_start, old_len, new_start, new_len, tuple(body)))

        path = new_path or old_path
        if path is None:
            # Header without ---/+++ lines: fall back to the git header.
            _, fallback_old, fallback_new = _header(raw_header)
            path = fallback_new or fallback_old or f"file-{len(files)}"
        files.append(FileDiff(path=path, header="\n".join(header_lines), hunks=tuple(hunks), binary=binary))
        _ = start
    return files


def added_lines(files: Iterable[FileDiff] | FileDiff) -> list[tuple[int, str]]:
    """Return (new-file line number, text without the leading '+') for added lines."""
    if isinstance(files, FileDiff):
        files = [files]
    result: list[tuple[int, str]] = []
    for file in files:
        for hunk in file.hunks:
            number = hunk.new_start
            for line in hunk.lines:
                marker = line[:1]
                if marker == "+":
                    result.append((number, line[1:]))
                    number += 1
                elif marker == " ":
                    number += 1
                elif marker == "-":
                    continue
                # '\ No newline at end of file' has no line number impact.
    return result


def added_line_map(files: Iterable[FileDiff]) -> dict[str, dict[int, str]]:
    return {file.path: dict(added_lines(file)) for file in files}


def context_lines(file: FileDiff, line: int, radius: int = 2) -> list[tuple[int, str]]:
    """New-file line numbers to text for context and added lines around ``line``."""
    known: dict[int, str] = {}
    for hunk in file.hunks:
        number = hunk.new_start
        for raw in hunk.lines:
            marker = raw[:1]
            if marker in (" ", "+"):
                known[number] = raw[1:]
                number += 1
            elif marker == "-":
                continue
    return sorted((n, text) for n, text in known.items() if line - radius <= n <= line + radius)


def split_batches(files: list[FileDiff], max_changed_lines: int = 120) -> list[Batch]:
    """Greedy lossless split. A hunk is atomic; only hunk boundaries split batches."""
    limit = max(1, int(max_changed_lines))
    batches: list[Batch] = []
    current_entries: list[list[object]] = []  # [FileDiff, hunks, changed_lines]
    current_lines = 0

    def flush() -> None:
        nonlocal current_entries, current_lines
        if not current_entries:
            return
        built = tuple(
            replace(entry[0], hunks=tuple(entry[1]))  # type: ignore[arg-type]
            for entry in current_entries
        )
        batches.append(Batch(id=f"batch-{len(batches) + 1:03d}", files=built))
        current_entries = []
        current_lines = 0

    for file in files:
        if file.binary or not file.hunks:
            if not current_entries:
                current_entries.append([file, [], 0])
            else:
                current_entries.append([file, [], 0])
            continue
        for hunk in file.hunks:
            weight = hunk.changed_lines()
            if current_entries and current_lines + weight > limit:
                flush()
            entry = next((item for item in current_entries if item[0].path == file.path), None)  # type: ignore[index]
            if entry is None:
                entry = [file, [], 0]
                current_entries.append(entry)
            entry[1].append(hunk)  # type: ignore[union-attr]
            entry[2] = int(entry[2]) + weight  # type: ignore[arg-type]
            current_lines += weight
    flush()
    return batches


def coverage(files: list[FileDiff], batches: list[Batch]) -> bool:
    """True when every original hunk appears in exactly one batch."""
    seen: list[tuple[str, int]] = []
    for file in files:
        seen.extend((file.path, id(hunk)) for hunk in file.hunks)
    batched: list[tuple[str, int]] = []
    for batch in batches:
        for file in batch.files:
            batched.extend((file.path, id(hunk)) for hunk in file.hunks)
    return sorted(seen) == sorted(batched)
