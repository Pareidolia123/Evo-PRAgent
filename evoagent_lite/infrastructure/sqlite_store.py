"""SQLite persistence for runs, checkpoints, tool index, context index and versions."""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    input_hash TEXT NOT NULL,
    input_diff TEXT NOT NULL,
    budget INTEGER NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued',
    meta_json TEXT NOT NULL,
    report_json TEXT,
    tenant TEXT NOT NULL DEFAULT 'default',
    repo TEXT NOT NULL DEFAULT 'default',
    repo_version_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nodes (
    run_id TEXT NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    output_json TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, name)
);
CREATE TABLE IF NOT EXISTS sessions (
    run_id TEXT NOT NULL,
    name TEXT NOT NULL,
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, name)
);
CREATE TABLE IF NOT EXISTS tool_results (
    run_id TEXT NOT NULL,
    session TEXT NOT NULL,
    idx INTEGER NOT NULL,
    tool TEXT NOT NULL,
    args_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, session, idx)
);
CREATE TABLE IF NOT EXISTS context_entries (
    run_id TEXT NOT NULL,
    ref TEXT NOT NULL,
    kind TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    path TEXT,
    line INTEGER,
    content TEXT,
    digest TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, ref)
);
CREATE TABLE IF NOT EXISTS memories (
    tenant TEXT NOT NULL,
    repo TEXT NOT NULL,
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    content TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant, repo, scope, key)
);
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    body_json TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (kind, name, version)
);
CREATE TABLE IF NOT EXISTS activations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    activated_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
"""


class Store:
    def __init__(self, path: str, *, timeout: float = 10.0) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._timeout = timeout
        with self._db() as db:
            db.executescript(SCHEMA)
            self._migrate(db)

    @staticmethod
    def _migrate(db: sqlite3.Connection) -> None:
        columns = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
        if "repo_version_json" not in columns:
            db.execute("ALTER TABLE runs ADD COLUMN repo_version_json TEXT NOT NULL DEFAULT '{}'")

    @contextlib.contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            db = sqlite3.connect(self.path, timeout=self._timeout)
            db.row_factory = sqlite3.Row
            try:
                db.execute("PRAGMA journal_mode=WAL")
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()

    # -- runs -------------------------------------------------------------
    def create_run(
        self,
        run_id: str,
        input_hash: str,
        input_diff: str,
        budget: int,
        meta: dict[str, Any],
        *,
        tenant: str = "default",
        repo: str = "default",
        repo_version: dict[str, Any] | None = None,
        status: str = "queued",
    ) -> None:
        now = _now()
        with self._db() as db:
            db.execute(
                "INSERT INTO runs (id, input_hash, input_diff, budget, meta_json, status, tenant, repo, "
                "repo_version_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    input_hash,
                    input_diff,
                    int(budget),
                    _json(meta),
                    status,
                    tenant,
                    repo,
                    _json(repo_version or {}),
                    now,
                    now,
                ),
            )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT id, status, budget, used, tenant, repo, created_at, updated_at, input_hash "
                "FROM runs ORDER BY created_at DESC, id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    def add_budget(self, run_id: str, delta: int) -> dict[str, Any]:
        with self._db() as db:
            db.execute(
                "UPDATE runs SET budget = budget + ?, updated_at = ? WHERE id = ?",
                (int(delta), _now(), run_id),
            )
            row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(run_id)
        return dict(row)

    def try_charge(self, run_id: str, amount: int = 1) -> bool:
        with self._db() as db:
            row = db.execute("SELECT budget, used FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                return False
            if int(row["used"]) + amount > int(row["budget"]):
                return False
            db.execute(
                "UPDATE runs SET used = used + ?, updated_at = ? WHERE id = ?",
                (amount, _now(), run_id),
            )
            return True

    def set_run_status(self, run_id: str, status: str) -> None:
        with self._db() as db:
            db.execute("UPDATE runs SET status = ?, updated_at = ? WHERE id = ?", (status, _now(), run_id))

    def finish_run(self, run_id: str, status: str, report: dict[str, Any]) -> None:
        with self._db() as db:
            db.execute(
                "UPDATE runs SET status = ?, report_json = ?, updated_at = ? WHERE id = ?",
                (status, _json(report), _now(), run_id),
            )

    # -- node / session checkpoints --------------------------------------
    def get_node(self, run_id: str, name: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM nodes WHERE run_id = ? AND name = ?", (run_id, name)
            ).fetchone()
        return dict(row) if row else None

    def put_node(self, run_id: str, name: str, status: str, output: Any = None) -> None:
        with self._db() as db:
            db.execute(
                "INSERT INTO nodes (run_id, name, status, output_json, updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id, name) DO UPDATE SET status = excluded.status, "
                "output_json = excluded.output_json, updated_at = excluded.updated_at",
                (run_id, name, status, None if output is None else _json(output), _now()),
            )

    def get_session(self, run_id: str, name: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT state_json FROM sessions WHERE run_id = ? AND name = ?", (run_id, name)
            ).fetchone()
        return json.loads(row["state_json"]) if row else None

    def put_session(self, run_id: str, name: str, state: dict[str, Any]) -> None:
        with self._db() as db:
            db.execute(
                "INSERT INTO sessions (run_id, name, state_json, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(run_id, name) DO UPDATE SET state_json = excluded.state_json, "
                "updated_at = excluded.updated_at",
                (run_id, name, _json(state), _now()),
            )

    # -- tool result index ------------------------------------------------
    def put_tool_result(
        self,
        run_id: str,
        session: str,
        idx: int,
        tool: str,
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> str:
        digest = _digest(result)
        with self._db() as db:
            db.execute(
                "INSERT INTO tool_results (run_id, session, idx, tool, args_json, result_json, digest, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id, session, idx) DO UPDATE SET tool = excluded.tool, "
                "args_json = excluded.args_json, result_json = excluded.result_json, digest = excluded.digest",
                (run_id, session, int(idx), tool, _json(args), _json(result), digest, _now()),
            )
        return digest

    def get_tool_result(self, run_id: str, session: str, idx: int) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM tool_results WHERE run_id = ? AND session = ? AND idx = ?",
                (run_id, session, int(idx)),
            ).fetchone()
        if row is None:
            return None
        return {
            "tool": row["tool"],
            "args": json.loads(row["args_json"]),
            "result": json.loads(row["result_json"]),
            "digest": row["digest"],
            "created_at": row["created_at"],
        }

    def list_tool_results(self, run_id: str) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT session, idx, tool, digest FROM tool_results WHERE run_id = ? ORDER BY session, idx",
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # -- context index ----------------------------------------------------
    def put_context_entry(
        self,
        run_id: str,
        ref: str,
        kind: str,
        *,
        source: str = "",
        path: str | None = None,
        line: int | None = None,
        content: str | None = None,
        digest: str | None = None,
        summary: str = "",
    ) -> None:
        if digest is None:
            digest = hashlib.sha256((content or summary).encode("utf-8")).hexdigest()
        with self._db() as db:
            db.execute(
                "INSERT INTO context_entries (run_id, ref, kind, source, path, line, content, digest, summary, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id, ref) DO UPDATE SET kind = excluded.kind, source = excluded.source, "
                "path = excluded.path, line = excluded.line, content = excluded.content, "
                "digest = excluded.digest, summary = excluded.summary",
                (run_id, ref, kind, source, path, line, content, digest, summary, _now()),
            )

    def get_context_entry(self, run_id: str, ref: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM context_entries WHERE run_id = ? AND ref = ?", (run_id, ref)
            ).fetchone()
        return dict(row) if row else None

    def count_context_entries(self, run_id: str) -> int:
        with self._db() as db:
            row = db.execute(
                "SELECT COUNT(*) AS n FROM context_entries WHERE run_id = ?", (run_id,)
            ).fetchone()
        return int(row["n"]) if row else 0

    def list_context_refs(self, run_id: str, limit: int = 10) -> list[str]:
        with self._db() as db:
            rows = db.execute(
                "SELECT ref FROM context_entries WHERE run_id = ? ORDER BY created_at, ref LIMIT ?",
                (run_id, int(limit)),
            ).fetchall()
        return [row["ref"] for row in rows]

    # -- memory -----------------------------------------------------------
    def upsert_memory(
        self,
        tenant: str,
        repo: str,
        scope: str,
        key: str,
        content: str,
        tags: str = "",
    ) -> None:
        now = _now()
        with self._db() as db:
            db.execute(
                "INSERT INTO memories (tenant, repo, scope, key, content, tags, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(tenant, repo, scope, key) DO UPDATE SET content = excluded.content, "
                "tags = excluded.tags, updated_at = excluded.updated_at",
                (tenant, repo, scope, key, content, tags, now, now),
            )

    def get_memory(self, tenant: str, repo: str, scope: str, key: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM memories WHERE tenant = ? AND repo = ? AND scope = ? AND key = ?",
                (tenant, repo, scope, key),
            ).fetchone()
        return dict(row) if row else None

    def list_memories(
        self, tenant: str, repo: str, scope: str | tuple[str, ...] | list[str] | None = None
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM memories WHERE tenant = ? AND repo = ?"
        params: list[Any] = [tenant, repo]
        if isinstance(scope, str):
            query += " AND scope = ?"
            params.append(scope)
        elif scope:
            placeholders = ", ".join("?" for _ in scope)
            query += f" AND scope IN ({placeholders})"
            params.extend(scope)
        query += " ORDER BY updated_at DESC"
        with self._db() as db:
            rows = db.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    # -- versioned strategies --------------------------------------------
    def next_version_number(self, kind: str, name: str) -> int:
        with self._db() as db:
            row = db.execute(
                "SELECT COALESCE(MAX(version), 0) AS n FROM versions WHERE kind = ? AND name = ?",
                (kind, name),
            ).fetchone()
        return int(row["n"]) + 1

    def insert_version(
        self,
        kind: str,
        name: str,
        body: dict[str, Any],
        reason: str,
        *,
        status: str = "candidate",
        evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = _now()
        with self._db() as db:
            row = db.execute(
                "SELECT COALESCE(MAX(version), 0) AS n FROM versions WHERE kind = ? AND name = ?",
                (kind, name),
            ).fetchone()
            version = int(row["n"]) + 1
            cursor = db.execute(
                "INSERT INTO versions (kind, name, version, body_json, reason, status, evidence_json, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (kind, name, version, _json(body), reason, status, _json(evidence or {}), now, now),
            )
            version_id = cursor.lastrowid
        return self.get_version(int(version_id))  # type: ignore[arg-type]

    def get_version(self, version_id: int) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM versions WHERE id = ?", (int(version_id),)).fetchone()
        return self._version_row(row)

    def get_version_by(self, kind: str, name: str, version: int) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM versions WHERE kind = ? AND name = ? AND version = ?",
                (kind, name, int(version)),
            ).fetchone()
        return self._version_row(row)

    def list_versions(self, kind: str | None = None, name: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM versions WHERE 1=1"
        params: list[Any] = []
        if kind is not None:
            query += " AND kind = ?"
            params.append(kind)
        if name is not None:
            query += " AND name = ?"
            params.append(name)
        query += " ORDER BY created_at DESC, version DESC"
        with self._db() as db:
            rows = db.execute(query, params).fetchall()
        return [self._version_row(row) for row in rows if row is not None]  # type: ignore[misc]

    def update_version(
        self, version_id: int, status: str, evidence: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        with self._db() as db:
            if evidence is not None:
                db.execute(
                    "UPDATE versions SET status = ?, evidence_json = ?, updated_at = ? WHERE id = ?",
                    (status, _json(evidence), _now(), int(version_id)),
                )
            else:
                db.execute(
                    "UPDATE versions SET status = ?, updated_at = ? WHERE id = ?",
                    (status, _now(), int(version_id)),
                )
        return self.get_version(int(version_id))

    def active_version(self, kind: str, name: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT v.* FROM activations a JOIN versions v "
                "ON v.kind = a.kind AND v.name = a.name AND v.version = a.version "
                "WHERE a.kind = ? AND a.name = ? AND a.active = 1 ORDER BY a.id DESC LIMIT 1",
                (kind, name),
            ).fetchone()
        return self._version_row(row)

    def active_versions(self, kind: str | None = None) -> list[dict[str, Any]]:
        query = (
            "SELECT v.* FROM activations a JOIN versions v "
            "ON v.kind = a.kind AND v.name = a.name AND v.version = a.version WHERE a.active = 1"
        )
        params: list[Any] = []
        if kind is not None:
            query += " AND a.kind = ?"
            params.append(kind)
        query += " ORDER BY a.id"
        with self._db() as db:
            rows = db.execute(query, params).fetchall()
        return [self._version_row(row) for row in rows if row is not None]  # type: ignore[misc]

    def activate_version(self, kind: str, name: str, version: int) -> dict[str, Any]:
        now = _now()
        with self._db() as db:
            current = db.execute(
                "SELECT id, version FROM activations WHERE kind = ? AND name = ? AND active = 1 ORDER BY id DESC LIMIT 1",
                (kind, name),
            ).fetchone()
            if current is not None:
                db.execute("UPDATE activations SET active = 0 WHERE id = ?", (current["id"],))
                if int(current["version"]) != int(version):
                    db.execute(
                        "UPDATE versions SET status = 'retired', updated_at = ? "
                        "WHERE kind = ? AND name = ? AND version = ?",
                        (now, kind, name, current["version"]),
                    )
            db.execute(
                "UPDATE versions SET status = 'active', updated_at = ? "
                "WHERE kind = ? AND name = ? AND version = ?",
                (now, kind, name, version),
            )
            db.execute(
                "INSERT INTO activations (kind, name, version, activated_at, active) VALUES (?, ?, ?, ?, 1)",
                (kind, name, int(version), now),
            )
        active = self.get_version_by(kind, name, version)
        if active is None:
            raise KeyError(f"{kind}/{name} v{version}")
        return active

    def rollback(self, kind: str, name: str) -> dict[str, Any] | None:
        now = _now()
        with self._db() as db:
            current = db.execute(
                "SELECT * FROM activations WHERE kind = ? AND name = ? AND active = 1 ORDER BY id DESC LIMIT 1",
                (kind, name),
            ).fetchone()
            if current is None:
                return None
            previous = db.execute(
                "SELECT * FROM activations WHERE kind = ? AND name = ? AND id < ? ORDER BY id DESC LIMIT 1",
                (kind, name, current["id"]),
            ).fetchone()
            if previous is None:
                return None
            db.execute(
                "UPDATE versions SET status = 'rolled_back', updated_at = ? "
                "WHERE kind = ? AND name = ? AND version = ?",
                (now, kind, name, current["version"]),
            )
            db.execute("UPDATE activations SET active = 0 WHERE id = ?", (current["id"],))
            db.execute(
                "UPDATE versions SET status = 'active', updated_at = ? "
                "WHERE kind = ? AND name = ? AND version = ?",
                (now, kind, name, previous["version"]),
            )
            db.execute(
                "INSERT INTO activations (kind, name, version, activated_at, active) VALUES (?, ?, ?, ?, 1)",
                (kind, name, previous["version"], now),
            )
        return self.get_version_by(kind, name, previous["version"])

    def deactivate(self, kind: str, name: str) -> None:
        """Remove the active marker for a track (used when rolling back a first release)."""
        now = _now()
        with self._db() as db:
            current = db.execute(
                "SELECT * FROM activations WHERE kind = ? AND name = ? AND active = 1 "
                "ORDER BY id DESC LIMIT 1",
                (kind, name),
            ).fetchone()
            if current is None:
                return
            db.execute(
                "UPDATE versions SET status = 'rolled_back', updated_at = ? "
                "WHERE kind = ? AND name = ? AND version = ?",
                (now, kind, name, current["version"]),
            )
            db.execute("UPDATE activations SET active = 0 WHERE id = ?", (current["id"],))

    @staticmethod
    def _version_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["body"] = json.loads(data.pop("body_json"))
        data["evidence"] = json.loads(data.pop("evidence_json"))
        return data
