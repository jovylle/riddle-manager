# Riddle Manager: operating guide

Local store, web UI, REST API, MCP server and CLI for horror riddles (Tagalog and English). Python standard library only. Design: `docs/riddle-manager-plan.md`, `docs/decisions/0003-standalone-repo-and-stack.md`. Module and API shapes: `docs/riddle-manager-contracts.md`.

## Where things live

| What | Where |
|---|---|
| Code | `riddles/` in this repo |
| Database, backups, tokens, exports | `~/riddle-videos/manager/` (override with `RIDDLES_HOME`). Owner-only, never in git. |
| Source data for the first import (read only) | `~/riddle-videos/answers.md`, `episodes/`, and the cast JSON in the video repo |

## First run

```
python3 -m riddles init
python3 -m riddles import --dry-run      # counts only, nothing is written
python3 -m riddles import
python3 -m riddles verify                # counts only: rows, matched, mismatched
python3 -m riddles serve                 # prints http://127.0.0.1:8765/#token=... for the UI
```

`serve` listens on loopback only and makes a one-time admin token that exists in memory until it stops. It also takes a backup once a day while it runs.

## Tokens

```
python3 -m riddles token create --name video-thread --video-thread   # read + episodes:write, no answers
python3 -m riddles token create --name me --scopes riddles:read,riddles:write,answers:read,ai:use,episodes:write
python3 -m riddles token list
python3 -m riddles token revoke <id>
```

The token is printed once. Only a hash is stored. Never give a video thread `answers:read`.

## AI

Set a model command that reads a prompt on stdin and prints the reply (any command that reads the prompt on stdin and prints the reply). No API key lives in this repo.

```
export RIDDLES_AI_CMD='<cheap model command>'
export RIDDLES_AI_STRONG_CMD='<stronger model command>'   # optional, used for Tagalog, generate, rate
export RIDDLES_AI_DAILY_CAP=50                            # cost units per UTC day, default 50
```

AI never changes a riddle by itself. `edit` and `rate` store a pending change that you accept or reject. `generate` creates drafts. Only `rate`, `guesses` and the cast draft send the answer to the model.

## Encrypting the answers (vault)

```
export RIDDLES_PASSPHRASE='<long random phrase>'     # or RIDDLES_PASSPHRASE_FILE=<mode 600 file>, or type it when asked
python3 -m riddles vault init                         # encrypts every answer, alias and pending change in place
python3 -m riddles vault status
python3 -m riddles vault rekey                        # new passphrase from RIDDLES_NEW_PASSPHRASE or typed
python3 -m riddles vault seal FILE                    # FILE.enc, for anything you want to keep in a public place
python3 -m riddles vault open FILE.enc --out FILE     # never printed to the screen
```

After `init`, every command that opens the database needs the passphrase. Design and limits: `docs/decisions/0004-answer-vault.md`. Do not put the passphrase in a command line, a commit or a chat.

## Using it from a video thread (MCP)

Run `serve` yourself (it holds the passphrase). Give the thread only a token and the server address, never the passphrase or the database path. Do not edit MCP config or skills without the owner's yes. The entry looks like this:

```json
{"mcpServers": {"riddles": {
  "command": "python3", "args": ["-m", "riddles", "mcp"],
  "cwd": "<path to this repo>",
  "env": {"RIDDLES_API_URL": "http://127.0.0.1:8765", "RIDDLES_TOKEN": "<video-thread token>"}}}}
```

A thread then calls `next_riddle`, `get_prompt_safe_riddle`, `check_text_for_leaks`, `record_episode` and `mark_posted`. None of them return the answer. See `docs/riddle-manager-migration.md` for the skill changes.

### Over HTTP: a harness with a URL and a token (nothing installed)

The server also speaks MCP at `POST /mcp` (Streamable HTTP, JSON replies only, no streaming). A harness that accepts a remote MCP server connects with a URL and a bearer token. The same tools are listed, hidden by the token's scopes, exactly as over stdio. Placeholders only; use your own host and token:

```json
{"mcpServers": {"riddles": {
  "type": "http",
  "url": "https://<host>/mcp",
  "headers": {"Authorization": "Bearer <token>"}}}}
```

- Local test: `http://127.0.0.1:<port>/mcp` while `serve` runs.
- A token without `answers:read` never sees `get_answer`, and a token with no scopes sees no tools. Revoke a token alone with `python3 -m riddles token revoke <id>`.
- The server accepts only the Host names `localhost`, `127.0.0.1` and `[::1]`, and an `Origin` header must be same-origin or loopback. A public `https://<host>` therefore needs the hosting decision in `docs/decisions/0005-online-server.md` first. Until then, use loopback.
- `GET` and `DELETE` on `/mcp` return 405. Bodies are limited to 1 MB and must be `application/json`. Batches are refused.

## Backups and restore

`python3 -m riddles backup` copies the database to `<home>/backups/riddles-<UTC stamp>.db` (14 kept). To restore, stop `serve`, copy a backup over `<home>/riddles.db`, and start again. A scheduled backup is available through `launchd` or `cron` running the same command.

## Checks

`scripts/check.sh` is the single check. Answer safety is covered by `tests/test_riddles_core.py`, `tests/test_riddles_api.py`, `tests/test_riddles_mcp.py` and `tests/test_riddles_e2e.py`, which fail if a made-up answer shows up in any response meant for a token without `answers:read`.

## Limits worth knowing

- With the vault off, the answer guard is software, not a lock. With the vault on, the answers in `riddles.db` are ciphertext, but whoever has the passphrase (or a running `serve` and an admin token) can read them.
- `check_text_for_leaks` is rate limited per token so it cannot be used to guess the answer.
- The chat answers in one piece (no streaming yet).
