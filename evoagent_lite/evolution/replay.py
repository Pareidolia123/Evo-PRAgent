"""Synthetic replay cases for validation, holdout and bad-fix verification.

Each case records the code version, expected findings and verification steps.
Validation cases are visible to candidate generation; holdout cases are only
evaluated after a candidate passes validation.
"""

from __future__ import annotations

from typing import Any

from .cases import ReplayCase

VALIDATION_VERSION = "synthetic-validation@r1"
HOLDOUT_VERSION = "synthetic-holdout@r1"


def new_file_diff(path: str, lines: list[str]) -> str:
    hunk = f"@@ -0,0 +1,{len(lines)} @@"
    body = "\n".join("+" + line for line in lines)
    return (
        f"diff --git a/{path} b/{path}\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        f"+++ b/{path}\n"
        f"{hunk}\n{body}\n"
    )


def case(
    case_id: str,
    path: str,
    lines: list[str],
    expected: list[tuple[str, int]],
    *,
    kind: str = "missed",
    code_version: str = VALIDATION_VERSION,
    verification_steps: tuple[str, ...] = ("compile:python",),
    fix_lines: list[str] | None = None,
    fix_path: str | None = None,
    description: str = "",
) -> ReplayCase:
    return ReplayCase(
        id=case_id,
        kind=kind,
        diff=new_file_diff(path, lines),
        expected=tuple({"rule": rule, "path": path, "line": line} for rule, line in expected),
        code_version=code_version,
        verification_steps=verification_steps,
        fix_diff=new_file_diff(fix_path or path, fix_lines) if fix_lines is not None else None,
        description=description,
    )


def validation_cases() -> list[ReplayCase]:
    version = VALIDATION_VERSION
    return [
        case(
            "v01-security-eval",
            "app.py",
            ["def run(user_input):", "    return eval(user_input)"],
            [("SEC001", 2)],
            code_version=version,
            description="missed case: dynamic code execution",
        ),
        case(
            "v02-hardcoded-secret",
            "config.py",
            ['API_KEY = "sk-demo-12345"', "DEBUG = False"],
            [("SEC002", 1)],
            code_version=version,
            description="missed case: hardcoded credential",
        ),
        case(
            "v03-bare-except",
            "service.py",
            ["def load(path):", "    try:", "        return open(path).read()", "    except:", '        return ""'],
            [("COR001", 4)],
            code_version=version,
            description="missed case: bare except",
        ),
        case(
            "v04-mutable-default",
            "helpers.py",
            ["def collect(items=[]):", "    items.append(1)", "    return items"],
            [("COR002", 1)],
            code_version=version,
            description="missed case: mutable default argument",
        ),
        case(
            "v05-sql-interpolation",
            "db.py",
            ["def find(cursor, name):", '    return cursor.execute(f"SELECT * FROM users WHERE name = \'{name}\'")'],
            [("SEC003", 2)],
            code_version=version,
            description="missed case: SQL statement built with interpolation",
        ),
        case(
            "v06-equals-none",
            "checks.py",
            ["def valid(user):", "    if user == None:", "        return False", "    return True"],
            [("COR003", 2)],
            code_version=version,
            description="missed case: equality comparison with None",
        ),
        case(
            "v07-combined",
            "mixed.py",
            [
                "import os",
                'API_KEY = "sk-demo-99999"',
                "def run(value):",
                "    return eval(value)",
                "def read(rows=[]):",
                "    return rows",
            ],
            [("SEC002", 2), ("SEC001", 4), ("COR002", 5)],
            code_version=version,
            description="missed case: several issues in one file",
        ),
        case(
            "v08-clean",
            "clean.py",
            ["def add(a, b):", "    return a + b"],
            [],
            kind="clean",
            code_version=version,
            description="clean control case",
        ),
        case(
            "v09-output-clean",
            "cli.py",
            ["def main():", '    print("boot")', '    print("loading")', '    print("done")'],
            [],
            kind="clean",
            code_version=version,
            description="clean case: print statements are not findings",
        ),
        case(
            "v10-is-none",
            "is_none.py",
            ["def missing(value):", "    return value is None"],
            [],
            kind="clean",
            code_version=version,
            description="clean case: identity comparison with None",
        ),
        case(
            "v11-none-in-string",
            "legacy.py",
            [
                "def describe(value):",
                '    text = "legacy syntax: if value == None: pass"',
                "    return text",
            ],
            [],
            kind="false_positive",
            code_version=version,
            description="false positive case: None comparison inside a string literal",
        ),
        case(
            "v12-bad-eval-fix",
            "runner.py",
            ["def run(code):", "    return eval(code)"],
            [("SEC001", 2)],
            kind="bad_fix",
            code_version=version,
            verification_steps=("compile:python", "rescan:enabled"),
            fix_lines=["def run(code):", "    return eval(code, {})"],
            description="bad fix: wraps eval with an empty globals dict but keeps eval",
        ),
    ]


def holdout_cases() -> list[ReplayCase]:
    version = HOLDOUT_VERSION
    return [
        case(
            "h01-sql-fstring",
            "query.py",
            ["def q(cursor, uid):", '    cursor.execute(f"SELECT * FROM t WHERE id = {uid}")'],
            [("SEC003", 2)],
            code_version=version,
            description="holdout: SQL f-string interpolation",
        ),
        case(
            "h02-sql-concat",
            "repo.py",
            ["def q(cur, name):", '    cur.execute("SELECT * FROM t WHERE name = " + name)'],
            [("SEC003", 2)],
            code_version=version,
            description="holdout: SQL string concatenation",
        ),
        case(
            "h03-none-a",
            "flags.py",
            ["def enabled(value):", "    return value == None"],
            [],
            kind="clean",
            code_version=version,
            description="holdout clean case: legacy None comparison",
        ),
        case(
            "h04-none-b",
            "flags2.py",
            ["def check(x):", "    if x != None:", "        return 1", "    return 0"],
            [],
            kind="clean",
            code_version=version,
            description="holdout clean case: legacy None comparison",
        ),
        case(
            "h05-none-c",
            "options.py",
            ["def check(value):", "    return value == None"],
            [],
            kind="clean",
            code_version=version,
            description="holdout clean case: legacy None comparison",
        ),
        case(
            "h06-none-d",
            "legacy.py",
            ["def used(value):", "    if value == None:", "        return False", "    return True"],
            [],
            kind="clean",
            code_version=version,
            description="holdout clean case: legacy None comparison",
        ),
        case(
            "h07-clean",
            "util.py",
            ["def clamp(x):", "    return max(0, min(1, x))"],
            [],
            kind="clean",
            code_version=version,
            description="holdout clean control",
        ),
        case(
            "h08-auth",
            "auth.py",
            [
                'ACCESS_TOKEN = "abcd1234"',
                "def read():",
                "    try:",
                "        return 1",
                "    except:",
                "        return 0",
            ],
            [("SEC002", 1), ("COR001", 5)],
            code_version=version,
            description="holdout: credential and bare except",
        ),
        case(
            "h09-eval",
            "runner.py",
            ["def run(code):", "    return eval(code)"],
            [("SEC001", 2)],
            code_version=version,
            description="holdout: dynamic code execution",
        ),
        case(
            "h10-clean",
            "main.py",
            ["def main():", "    return 0"],
            [],
            kind="clean",
            code_version=version,
            description="holdout clean control",
        ),
        case(
            "h11-bad-except-fix",
            "loader.py",
            ["def load():", "    try:", "        return 1", "    except:", "        return 0"],
            [("COR001", 4)],
            kind="bad_fix",
            code_version=version,
            verification_steps=("compile:python", "rescan:enabled"),
            fix_lines=["def load():", "    try:", "        return 1", "    except:", "        return None"],
            description="bad fix: changes the fallback value but keeps the bare except",
        ),
    ]


def replay_payload(cases: list[ReplayCase]) -> list[dict[str, Any]]:
    return [case.to_dict() for case in cases]
