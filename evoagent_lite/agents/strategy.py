"""Default Prompt/Skill artifacts and loading of the active strategy version."""

from __future__ import annotations

from typing import Any

from ..domain.strategy import normalize_prompt, normalize_skill
from ..infrastructure.sqlite_store import Store

DEFAULT_PROMPT = normalize_prompt(
    {
        "name": "worker",
        "role": "worker",
        "instructions": (
            "Gather tool evidence, cite the observation index and quote it, then finish. "
            "High-risk code, key evidence and recent tool results are shown first; use read_ref "
            "to fetch summarized early context or low-risk lines when needed."
        ),
        "suppress_rules": [],
        "source_cases": [],
    }
)

_DEFAULT_SKILLS = [
    normalize_skill(
        {
            "name": "core-review",
            "domain": "all",
            "instructions": "Scan added lines first, read context around the highest-risk hit, then finalize findings.",
            "add_rules": [],
            "require_verification": False,
            "verification_steps": [],
            "source_cases": [],
        }
    )
]


def default_skills() -> list[dict[str, Any]]:
    return [dict(skill) for skill in _DEFAULT_SKILLS]


def ensure_default_artifacts(store: Store) -> dict[str, Any]:
    prompt_row = store.active_version("prompt", "worker")
    if prompt_row is None:
        created = store.insert_version(
            "prompt", "worker", dict(DEFAULT_PROMPT), "baseline prompt", status="baseline"
        )
        prompt_row = store.activate_version("prompt", "worker", created["version"])
    skill_rows = store.active_versions("skill")
    if not skill_rows:
        for skill in default_skills():
            created = store.insert_version(
                "skill", skill["name"], skill, "baseline skill", status="baseline"
            )
            store.activate_version("skill", skill["name"], created["version"])
        skill_rows = store.active_versions("skill")
    return {"prompt": prompt_row, "skills": skill_rows}


def load_strategy(
    store: Store,
) -> tuple[dict[str, Any], dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    prompt_row = store.active_version("prompt", "worker")
    if prompt_row is None:
        prompt = dict(DEFAULT_PROMPT)
    else:
        prompt = normalize_prompt(prompt_row["body"])
    skill_rows = store.active_versions("skill")
    if skill_rows:
        skills = [normalize_skill(row["body"]) for row in skill_rows]
    else:
        skills = default_skills()
    return prompt, prompt_row, skills, skill_rows


def worker_instructions(prompt: dict[str, Any], skills: list[dict[str, Any]]) -> str:
    parts = [str(prompt.get("instructions", "")).strip()]
    for skill in skills:
        text = str(skill.get("instructions", "")).strip()
        additions = skill.get("add_rules", [])
        verification = skill.get("require_verification", False)
        extra = []
        if additions:
            extra.append("rules=" + ",".join(additions))
        if verification:
            extra.append("verification=required")
        suffix = f" [{'; '.join(extra)}]" if extra else ""
        if text:
            parts.append(f"Skill {skill.get('name')}: {text}{suffix}")
    return "\n".join(part for part in parts if part)


def strategy_summary(
    prompt: dict[str, Any],
    prompt_row: dict[str, Any] | None,
    skills: list[dict[str, Any]],
    skill_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    rows_by_name = {str(row["name"]): row for row in skill_rows}
    prompt_summary = {
        "name": prompt.get("name"),
        "version": prompt_row.get("version") if prompt_row else "default",
        "suppress_rules": list(prompt.get("suppress_rules", [])),
    }
    skill_summary = []
    for skill in skills:
        row = rows_by_name.get(str(skill.get("name")))
        skill_summary.append(
            {
                "name": skill.get("name"),
                "version": row.get("version") if row else "default",
                "add_rules": list(skill.get("add_rules", [])),
                "require_verification": bool(skill.get("require_verification", False)),
            }
        )
    return {"prompt": prompt_summary, "skills": skill_summary}
