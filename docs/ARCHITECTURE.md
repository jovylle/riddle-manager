# Architecture

## Purpose

The Riddle Manager stores, edits and serves horror riddles in Tagalog and English. It has a local SQLite store, a web UI, a REST API, an MCP server for video threads and a CLI. All of them call one core. Python standard library only.

Riddle answers are private. The database lives outside git in `~/riddle-videos/manager/` (override with `RIDDLES_HOME`).

## Modules

| Module | One responsibility |
|---|---|
| `riddles/models.py` | Constants, scopes, errors, `Principal`. No logic. |
| `riddles/leak.py` | Text normalisation and the answer leak check. Pure functions. |
| `riddles/db.py` | SQLite connection, schema, migrations. |
| `riddles/backend.py` | Model backends: a callable from prompt to text, and a JSON reply parser. |
| `riddles/vault.py` | Passphrase-based encryption of the answer fields (ADR 0004). |
| `riddles/core.py` | All operations, scope checks, answer redaction. The only door to the database. |
| `riddles/importers.py` | Read the answers table, cast JSON and episode folders (read only). |
| `riddles/exporters.py` | Write the answers table and cast JSON from the database. |
| `riddles/tokens.py` | Scoped bearer tokens, stored hashed. |
| `riddles/remote.py` | HTTP client with the same methods as `Core`, so the MCP server can run without the database or the passphrase. |
| `riddles/ai.py` | Prompts and AI features. Proposes changes, never applies them. |
| `riddles/chat.py` | Side chat that calls the same operations. |
| `riddles/api.py` | REST server and the static UI in `riddles/ui/`. |
| `riddles/mcp.py` | MCP server over stdio. |
| `riddles/cli.py`, `riddles/__main__.py` | Command line. |

## Allowed imports (checked by `scripts/boundaries.py`)

```
models, leak, db, backend -> nothing in riddles/
vault, tokens, remote -> models
core -> models, leak, db, vault
importers -> models, core, leak
exporters -> models, core
ai -> models, core, leak, backend
chat -> models, core, ai, backend
api -> models, core, ai, chat, importers, exporters, tokens, db
mcp -> models, core, ai, chat, tokens
cli -> everything above
```

## Where new code goes

- A new operation: `riddles/core.py`, then expose it in `riddles/api.py`, `riddles/mcp.py` and `riddles/cli.py`. No logic lives in a transport.
- A new module needs a row here, an entry in `LAYERS` in `scripts/boundaries.py` and, if it changes a rule, an ADR in `docs/decisions/`.

## Must never happen

- A third-party import. Standard library only.
- A real riddle answer in git, code, tests, docs, logs or chat output.
- A caller without `answers:read` receiving an answer, an alias or text containing one.
- A write into `~/riddle-videos/` other than its manager folder, or into the video repo.
- A new top-level folder outside this layout: `riddles/`, `tests/`, `docs/`, `scripts/`, `.ai/`, `.github/`, `.githooks/`.

## Checks

`scripts/check.sh` is the single check. See `docs/decisions/0001-single-check-command.md`.
