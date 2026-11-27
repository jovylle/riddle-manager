"""Anti-weakening gate. Compares the working tree to a base and fails on:
  - new suppressions (type: ignore, noqa, skipped tests)
  - fewer test functions than the base
  - changes to protected config (type, lint, CI, check scripts, rules, safety gate)
    unless CONFIG_CHANGE=1 (set it deliberately, and label the PR as a config change).

Base: $GUARD_BASE, else the merge-base with main. No base found means nothing to compare, so it passes with a note.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

PROTECTED = (
    "pyproject.toml", "scripts/", ".github/", ".githooks/", "AGENTS.md", "CLAUDE.md",
    "docs/ARCHITECTURE.md", ".ai/baseline.json",
)
SUPPRESSION = re.compile(
    r"#\s*type:\s*ignore|#\s*noqa|pytest\.mark\.skip|unittest\.skip|@(?:unittest\.)?skip|\.skipTest\("
)
TEST_DEF = re.compile(r"^\s*def test_\w+")


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False).stdout


def base_ref() -> str:
    explicit = os.environ.get("GUARD_BASE")
    if explicit:
        return explicit
    for candidate in ("origin/main", "main"):
        found = git("merge-base", "HEAD", candidate).strip()
        if found:
            return found
    return ""


def problems(diff: str, changed: list[str], allow_config: bool) -> list[str]:
    out: list[str] = []
    tests_added = tests_removed = 0
    current = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[6:]
        elif line.startswith("+") and not line.startswith("+++"):
            if current.endswith(".py") and SUPPRESSION.search(line):
                out.append(f"new suppression in {current}: {line[1:].strip()}")
            tests_added += bool(current.startswith("tests/") and TEST_DEF.match(line[1:]))
        elif line.startswith("-") and not line.startswith("---"):
            tests_removed += bool(current.startswith("tests/") and TEST_DEF.match(line[1:]))
    if tests_removed > tests_added:
        out.append(f"{tests_removed - tests_added} test function(s) removed")
    touched = [f for f in changed if f.startswith(PROTECTED) or f in PROTECTED]
    if touched and not allow_config:
        out.append(f"protected files changed without CONFIG_CHANGE=1: {', '.join(touched)}")
    return out


def main() -> int:
    base = base_ref()
    if not base:
        print("weakening: no base to compare, skipped")
        return 0
    diff = git("diff", "-U0", base, "--", ".")
    changed = git("diff", "--name-only", base, "--", ".").split()
    errors = problems(diff, changed, os.environ.get("CONFIG_CHANGE") == "1")
    for e in errors:
        print("FAIL:", e)
    print(f"weakening: {len(errors)} problem(s) against {base[:10]}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
