"""Capture a repository version for a review run."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _file_digests(root: Path, paths: list[str]) -> dict[str, str]:
    digests: dict[str, str] = {}
    for path in sorted(set(paths)):
        target = (root / path).resolve()
        try:
            target.relative_to(root.resolve())
        except ValueError:
            digests[path] = "outside-root"
            continue
        if target.is_file():
            try:
                digests[path] = _sha256(target.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                digests[path] = "unreadable"
        else:
            digests[path] = "missing"
    return digests


def _git(root: Path, *args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return proc.returncode, proc.stdout.strip()


def capture_repo_version(
    repo_root: str | None, diff_text: str, paths: list[str]
) -> dict[str, Any]:
    """Return a JSON-serializable version record.

    Git checkouts record HEAD plus tracked/untracked status; non-git checkouts
    record content digests of the diffed files. A diff-only run records the diff
    hash. ``digest`` is the stable field compared on resume.
    """
    diff_digest = _sha256(diff_text)
    if repo_root is None:
        return {
            "kind": "diff",
            "revision": diff_digest[:12],
            "dirty": False,
            "digest": diff_digest,
            "files": {},
        }
    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise ValueError(f"repo_root is not a directory: {repo_root}")

    code, inside = _git(root, "rev-parse", "--is-inside-work-tree")
    if code == 0 and inside == "true":
        code, head = _git(root, "rev-parse", "HEAD")
        if code == 0:
            status_code, status = _git(root, "status", "--porcelain")
            dirty = bool(status) if status_code == 0 else None
            files = _file_digests(root, paths)
            payload = {"head": head, "dirty": dirty, "files": files, "diff": diff_digest}
            digest = _sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False))
            return {
                "kind": "git",
                "revision": head,
                "dirty": dirty,
                "digest": digest,
                "files": files,
            }

    files = _file_digests(root, paths)
    payload = {"files": files, "diff": diff_digest}
    digest = _sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False))
    return {
        "kind": "filesystem",
        "revision": digest[:12],
        "dirty": False,
        "digest": digest,
        "files": files,
    }


def assert_same_version(stored: dict[str, Any] | None, current: dict[str, Any]) -> None:
    if not stored:
        return
    if stored.get("digest") != current.get("digest"):
        raise RuntimeError(
            "repository version changed since the run started "
            f"(recorded {stored.get('kind')}:{stored.get('revision')}, "
            f"current {current.get('kind')}:{current.get('revision')})"
        )
