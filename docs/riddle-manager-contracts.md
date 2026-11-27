# Riddle Manager: module and API contracts

The shapes every door (REST, MCP, CLI, UI) agrees on. `riddles/core.py` is the only code that touches the database. See `docs/riddle-manager-plan.md` for the why and `docs/ARCHITECTURE.md` for the allowed imports.

## Rules that apply to every module

- Python 3.11+, standard library only. Full type annotations (mypy strict). No `# type: ignore`, no `# noqa`, no skipped tests.
- Real riddle answers are private. Code, tests, docs and logs use made-up fixtures only. Never print real answer data.
- A caller without `answers:read` never receives an answer, an alias, or text containing them. Do not work around `Core` to read the database directly.
- Errors are `RiddleError` subclasses from `riddles/models.py`. Each has an HTTP-style `code`.

## Core API (`riddles/core.py`)

`Core(conn)`; every method takes a `Principal` first. Reads need `riddles:read`. Writes need `riddles:write`. Episodes need `episodes:write`. AI helpers need `ai:use`. Methods: `create_riddle`, `get_riddle`, `update_riddle`, `set_status`, `delete_riddle`, `undelete_riddle`, `list_riddles`, `next_riddle`, `versions`, `restore_version`, `get_cast`, `set_cast`, `prompt_export`, `record_episode`, `episodes`, `mark_posted`, `add_wrong_guess`, `wrong_guesses`, `remove_wrong_guess`, `check_text`, `checks`, `find_duplicates`, `propose_change`, `get_change`, `pending_changes`, `accept_change`, `reject_change`, `create_session`, `sessions`, `add_message`, `messages`, `stats`, `backup`. A riddle ref is the integer id or the string code.

## Other module signatures

```python
# tokens.py
TokenStore(path).create(name, scopes) -> (token, id); .verify(token) -> Principal | None
TokenStore.list_tokens(); .revoke(id); .issue_ephemeral(name, scopes) -> token
# importers.py (read only on the source files)
import_answers_md(core, who, path: Path) -> dict
import_cast_json(core, who, path: Path, series: str) -> dict      # series "t" or "e"
import_episodes(core, who, episodes_dir: Path) -> dict
import_all(core, who, videos_dir: Path, cast_dir: Path) -> dict    # the three above, one report
verify_against(core, who, answers_md: Path) -> dict               # counts only: rows, matched, mismatched
# exporters.py
export_answers_md(core, who) -> str                                # needs answers:read
export_cast_json(core, who, series: str) -> dict                   # {"style": str, "cast": {key: {...}}}
# ai.py
Ai(core, cheap, strong=None, daily_cap=None, model_name="cli")
  .edit(who, ref, action, selection=None) -> change dict       # action: tighten|simpler|scarier|poetic
  .translate(who, ref, target_language) -> {"language", "text"}
  .generate(who, language=, count=, theme=, difficulty=) -> [riddle dict]
  .rate(who, ref) -> {"difficulty", "guessable_under_5s", "reason", "change"}
  .guesses(who, ref, count=5) -> [str]
  .cast_draft(who, ref) -> cast dict
# chat.py
Chat(core, ai).send(who, message, session_id=None, riddle_id=None) -> {"session_id", "reply", "changes": [change dict]}
# api.py
make_server(core, tokens, ai=None, chat=None, host="127.0.0.1", port=0, videos_dir=None, cast_dir=None) -> ThreadingHTTPServer
serve(core, tokens, ai, chat, host, port, videos_dir, cast_dir) -> None   # blocks
# mcp.py
McpServer(core, principal, ai=None).handle(message: dict) -> dict | None   # one JSON-RPC message in, reply or None out
run(core, principal, ai=None, stdin=sys.stdin, stdout=sys.stdout) -> None  # newline-delimited JSON-RPC
```

When `ai` or `chat` is None, AI routes and tools answer "AI is not configured" (HTTP 503, MCP tool error).

## REST API (`/api/v1`, JSON)

Auth: `Authorization: Bearer <token>` on everything except `GET /api/v1/health` and the static UI. Missing or bad token: 401. Missing scope: 403 (`RiddleError.code` maps to the status). Errors: `{"error": {"code": "<snake_case>", "message": "..."}}`. Request bodies are JSON, at most 1 MB. The server accepts only `Host` headers of `localhost`, `127.0.0.1` or `[::1]` (with any port), otherwise 403.

| Method and path | Core call |
|---|---|
| `GET /health` | `{ "ok": true }` |
| `GET /me`, `GET /stats` | principal name and scopes; `stats` |
| `GET /riddles?language&status&tag&q&include_deleted&limit&offset` | `list_riddles` |
| `POST /riddles` | `create_riddle` |
| `GET /riddles/next?language&status` | `next_riddle` (404 if none) |
| `POST /riddles/find-duplicates` `{text}` | `find_duplicates` |
| `GET, PATCH, DELETE /riddles/{ref}` | `get_riddle`, `update_riddle` (body is the changes, optional `reason`), `delete_riddle` |
| `POST /riddles/{ref}/undelete` | `undelete_riddle` |
| `GET /riddles/{ref}/versions`, `POST /riddles/{ref}/restore/{versionId}` | `versions`, `restore_version` |
| `GET /riddles/{ref}/checks` | `checks` |
| `GET, PUT /riddles/{ref}/cast` | `get_cast`, `set_cast` |
| `GET /riddles/{ref}/export` | `prompt_export` |
| `GET, POST /riddles/{ref}/episodes` | `episodes`, `record_episode` (body has `number` plus fields) |
| `POST /riddles/{ref}/episodes/{number}/posted` `{platforms, posted_at?}` | `mark_posted` |
| `GET, POST, DELETE /riddles/{ref}/wrong-guesses` | `wrong_guesses`, `add_wrong_guess {text}`, `remove_wrong_guess {text}` |
| `POST /leak-check` `{riddle, text}` | `check_text` (a caller without `answers:read` gets `{ok, message}` only) |
| `GET /changes?riddle=`, `POST /changes/{id}/accept`, `POST /changes/{id}/reject` | `pending_changes`, `accept_change`, `reject_change` |
| `POST /ai/edit` `{riddle, action, selection?}` | `Ai.edit` |
| `POST /ai/translate` `{riddle, language}` | `Ai.translate` |
| `POST /ai/generate` `{language, count, theme?, difficulty?}` | `Ai.generate` |
| `POST /ai/rate` `{riddle}`, `POST /ai/guesses` `{riddle, count?}`, `POST /ai/cast` `{riddle}` | `Ai.rate`, `Ai.guesses`, `Ai.cast_draft` |
| `POST /chat` `{message, session_id?, riddle_id?}` | `Chat.send` |
| `GET /chat/sessions`, `GET /chat/sessions/{id}` | `sessions`, `messages` |
| `POST /import` | `import_all` with the configured source folders (needs `riddles:write`) |
| `GET /export/answers-md` (needs `answers:read`), `GET /export/cast-json?series=t\|e` | exporters |
| `POST /backup` | `backup` into `<home>/backups` |

Static UI: `GET /` and `GET /ui/<file>` serve `riddles/ui/`. The UI reads its token from the URL fragment (`#token=...`), keeps it in `sessionStorage` and sends it as a bearer header.

## MCP tools (`riddles/mcp.py`)

Stdio, newline-delimited JSON-RPC 2.0. The server is started with a principal (from the `RIDDLES_TOKEN` env var). Tools the principal may not use are not listed and fail if called.

| Tool | Needs | Core call |
|---|---|---|
| `list_riddles`, `get_riddle`, `next_riddle`, `get_cast`, `get_prompt_safe_riddle`, `find_duplicates`, `check_text_for_leaks`, `list_episodes` | `riddles:read` | as named; `get_prompt_safe_riddle` is `prompt_export` |
| `create_riddle`, `update_riddle`, `set_status`, `set_cast` | `riddles:write` | as named |
| `record_episode`, `mark_posted` | `episodes:write` | as named |
| `suggest_edit`, `generate_riddles` | `ai:use` (+ write for generate) | `Ai.edit`, `Ai.generate` |
| `get_answer` | `answers:read` | returns answer and aliases |
