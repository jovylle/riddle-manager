# AGENTS.md

Guide for any AI agent working in this repo. Read it first. `CLAUDE.md` is a symlink to this file.

This repo is one project: the Riddle Manager. It sits in the lab folder, which holds many separate projects (the lab-agent repo has the guide to that folder). Do not mix it with its neighbours.

## What this repo is

A local store, web UI, REST API, MCP server and CLI for horror riddles in Tagalog and English. Standard library only. Layout and allowed imports: `docs/ARCHITECTURE.md`. Operating guide: `docs/riddle-manager.md`. Why it is built this way: `docs/decisions/`.

## Commands

- The single check: `scripts/check.sh` (the commit hook runs `scripts/check.sh --fast`). Run it before every commit.
- Tests only: `python3 -m unittest discover -s tests`.
- The manager: `python3 -m riddles <command>`. First run: `init`, `import --dry-run`, `import`, `verify`, `serve`. Full list in `docs/riddle-manager.md`.
- Never run `import`, `serve` or any command that opens the real database from a test. Tests set `RIDDLES_HOME` to a temp folder or use an in-memory database.

## Riddle answers are private

- Never put a real riddle answer in git, code, tests, docs, commit messages, logs or chat output. Tests use made-up fixtures.
- The database, backups, tokens and exports live outside git in `~/riddle-videos/manager/` (override with `RIDDLES_HOME`).
- Do not write into `~/riddle-videos/` (other than its manager folder) or into the video repo. Reading them is fine.
- Never show an answer in tool output. To check the import, use `import --dry-run` and `verify`, which print counts only.
- A video thread's token never gets `answers:read`. Threads use `mcp` with `RIDDLES_API_URL` and a token, never the database or the passphrase.
- The vault passphrase is never stored, printed, put in an argument, a commit or a chat. It comes from the environment, a mode-600 file or a terminal prompt.

## Rules the check enforces

- Standard library only. A new dependency needs a decision record in `docs/decisions/`.
- Layer rules between modules (`docs/ARCHITECTURE.md`, checked by `scripts/boundaries.py`).
- New top-level folders must be in the documented layout.
- No new `# type: ignore` or `# noqa`, no skipped tests, no fewer tests than the base. Protected files (the check scripts, `pyproject.toml`, CI, this file, `docs/ARCHITECTURE.md`) change only with `CONFIG_CHANGE=1` and a pull request labelled `config-change`.
- mypy strict, ruff and vulture run in CI. If they are not installed locally the check skips them, so write full type annotations by hand.

## Working rules

- Ask before: pushing, opening a pull request, deleting data, running a downloaded script, adding a network domain, changing repo visibility, and editing skills, MCP config, hooks or CI.
- No AI attribution in commits, pull requests, code, comments or docs. No co-author or "generated with" lines. Commit as the repo owner.
- Keep this file current when commands change. Verify each command before writing it here.
