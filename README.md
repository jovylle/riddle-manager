# riddle-manager

A local manager for horror riddles in Tagalog and English. It keeps the riddles, their casts and episodes in a SQLite file, and gives you a web UI, a REST API, an MCP server (so video-making agents can fetch the next riddle) and a command line. Python standard library only, no dependencies.

The one rule that shapes everything: **a riddle's answer is private.** It is stored separately, encrypted with a passphrase if you turn the vault on, never returned to a caller without the `answers:read` scope, and checked for in every prompt and caption.

## Quick start

```
python3 -m riddles init
python3 -m riddles import --dry-run   # counts only, writes nothing
python3 -m riddles serve              # prints a local URL with a one-time login token
```

The database lives in `~/riddle-videos/manager/` (set `RIDDLES_HOME` to change it), never in this repo. Details: `docs/riddle-manager.md`. How it is built and why: `docs/ARCHITECTURE.md` and `docs/decisions/`.

## Checks

```
scripts/check.sh
```

Runs layer checks, mypy strict, ruff, vulture, an anti-weakening gate and the tests (CI installs the first three).

## Status

Personal project, built for one owner's video workflow. No license is granted yet.
