# 0001. One check command, run by commit hook and CI

Status: accepted, 2026-11-26.

Many cheap agents will edit this repo. Rules written only in prose get ignored, so the rules run as code: `scripts/check.sh` covers syntax, layers, layout, rules sync, named paths, types, lint, dead code, the metric ratchet, anti-weakening and tests. The pre-commit hook runs `--fast`. CI runs the full check on every pull request and on main.

Locally a missing mypy, ruff or vulture is a SKIP. In CI (`CI` is set) it is a FAIL, so a machine without the tools can still run the rest.

Consequence: weakening the checks (new suppressions, fewer tests, edits to protected files) fails unless `CONFIG_CHANGE=1` is set on purpose and the pull request is labelled as a config change.
