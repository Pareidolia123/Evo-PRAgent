"""Core finding type shared by agents, gates and reports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3}


@dataclass
class Finding:
    rule: str
    path: str
    line: int
    severity: str
    message: str
    confidence: float = 0.0
    evidence: dict[str, Any] = field(default_factory=dict)
    source: str = ""

    def key(self) -> tuple[str, str, int]:
        return self.rule, self.path, self.line

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "path": self.path,
            "line": self.line,
            "severity": self.severity,
            "message": self.message,
            "confidence": self.confidence,
            "evidence": self.evidence,
            "source": self.source,
        }

    @classmethod
    def coerce(cls, value: Any) -> "Finding":
        """Normalize an untrusted model-produced dict into a Finding."""
        if not isinstance(value, dict):
            raise ValueError("finding must be an object")
        try:
            return cls(
                rule=str(value["rule"]),
                path=str(value["path"]),
                line=int(value["line"]),
                severity=str(value["severity"]).lower(),
                message=str(value["message"]),
                confidence=float(value.get("confidence", 0.0)),
                evidence=value.get("evidence") if isinstance(value.get("evidence"), dict) else {},
                source=str(value.get("source") or value.get("_source") or ""),
            )
        except KeyError as exc:
            raise ValueError(f"finding is missing field {exc.args[0]}") from exc
