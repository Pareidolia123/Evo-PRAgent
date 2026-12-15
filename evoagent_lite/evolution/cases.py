"""Replayable review cases: code version, verification steps and optional bad fix."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ReplayCase:
    id: str
    kind: str  # missed | false_positive | clean | bad_fix
    diff: str
    expected: tuple[dict[str, Any], ...]
    code_version: str
    verification_steps: tuple[str, ...] = ()
    fix_diff: str | None = None
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "diff": self.diff,
            "expected": [dict(item) for item in self.expected],
            "code_version": self.code_version,
            "verification_steps": list(self.verification_steps),
            "fix_diff": self.fix_diff,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "ReplayCase":
        return cls(
            id=str(value.get("id", "")),
            kind=str(value.get("kind", "review")),
            diff=str(value.get("diff", "")),
            expected=tuple(
                dict(item) for item in value.get("expected", []) if isinstance(item, dict)
            ),
            code_version=str(value.get("code_version", "unversioned")),
            verification_steps=tuple(str(step) for step in value.get("verification_steps", [])),
            fix_diff=value.get("fix_diff"),
            description=str(value.get("description", "")),
        )
