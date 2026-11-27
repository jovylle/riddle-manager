# 0003. The Riddle Manager is its own repo, Python standard library only

Status: accepted, 2026-11-27.

The manager was first built inside `lab-agent` (pull request 1 there) because that repo already had the checks and an agent core. That was wrong: `lab/` holds many separate projects, and the manager is not part of the agent. It now lives in its own repo, `lab/riddle-manager`.

Options considered for the stack:

| Option | Simplicity | Fits the repo rules | Reversible |
|---|---|---|---|
| A. Python standard library only | One language, one check | Yes, no dependency | Easy |
| B. Node, Hono and React | Second toolchain | Needs a new dependency decision | Medium |

Decision: A, as before.
- `sqlite3` for storage, `http.server` for REST and the UI, a hand-written JSON-RPC stdio server for MCP, plain HTML and JavaScript for the UI (no build step, no npm).
- The model command comes from `RIDDLES_AI_CMD`, run by `riddles/backend.py`. No API keys and no new network domain. This is a small copy of the backend idea in `lab-agent`; the two repos share no code.
- Riddle answers are private. The database lives outside git in `~/riddle-videos/manager/` (override with `RIDDLES_HOME`). Code, tests, docs and commits never contain a real answer. Tests use made-up fixtures.

Consequences: the UI is plain, not React. The REST API is the boundary, so a React UI can replace it later without touching the core.
