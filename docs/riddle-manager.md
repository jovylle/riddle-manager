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

`serve` listens on loopback only and makes a one-time admin token that exists in memory until it stops. It also takes a backup once a day while it runs. When `RIDDLES_PUBLIC_HOSTS` is set (a published server) no such token is made or printed: the line printed has no `#token=`, and the UI needs a token from `python3 -m riddles token create`. The API also refuses the in-memory token on any request that carries `CF-Access-Client-Id` or `CF-Connecting-IP` or a Host that is not loopback.

## Tokens

```
python3 -m riddles token create --name video-thread --video-thread   # read + episodes:write, no answers
python3 -m riddles token create --name me --scopes riddles:read,riddles:write,answers:read,ai:use,episodes:write
python3 -m riddles token list
python3 -m riddles token revoke <id>
python3 -m riddles token reset-quota <name>   # admin: clear a token name's stored-text quota (prints a count)
```

The token is printed once. Only a hash is stored. Never give a video thread `answers:read`.

## AI

Two ways to reach a model. Neither puts a key in this repo.

**A Claude-compatible endpoint** (Anthropic Messages API, `POST {base}/v1/messages`, standard library only). Point it at any compatible provider by config only:

```
export RIDDLES_LLM_BASE='https://llm.example.test/anthropic'   # base URL; a path prefix is allowed
export RIDDLES_LLM_MODEL='<cheap model id>'
export RIDDLES_LLM_STRONG_MODEL='<stronger model id>'         # optional; both tiers use RIDDLES_LLM_MODEL when unset
export RIDDLES_LLM_KEY_FILE='<path to a mode 600 file holding the key>'   # preferred
export RIDDLES_LLM_HOSTS='llm.example.test'                    # comma-separated hosts the base URL may use
export RIDDLES_LLM_SESSION_HEADER='<header name>'             # optional, for example x-opencode-session
```

`RIDDLES_LLM_KEY='<key>'` also works, but the key file is safer. The file must be mode 600 or stricter, or it is refused. Rules: https only (plain http only for 127.0.0.1, localhost, ::1); the base host must be in `RIDDLES_LLM_HOSTS`; no user name, query or fragment in the URL; redirects are refused; a reply is capped at 1 MiB; errors never show the key or the session id. Every request sends `User-Agent: riddle-manager/1`. If `RIDDLES_LLM_BASE` or `RIDDLES_LLM_MODEL` is set, the endpoint is used and the command settings below are ignored.

`RIDDLES_LLM_SESSION_HEADER` names a header that carries one opaque id, `rm-` plus random hex, created when the server starts and sent with every call. Leave it empty or unset to send no header. Use it only when the provider asks for a per-conversation header. The name is 1 to 64 letters, digits or hyphens, and it cannot be a header the client already sets (`x-api-key`, `anthropic-version`, `content-type`, `user-agent`).

**OpenCode Go example** (the gateway rejects requests with `MissingSessionID` unless the session header is sent):

```
export RIDDLES_LLM_BASE='https://opencode.ai/inference/go/anthropic'
export RIDDLES_LLM_MODEL='deepseek-v4.1-flash'
export RIDDLES_LLM_HOSTS='opencode.ai'
export RIDDLES_LLM_SESSION_HEADER='x-opencode-session'
export RIDDLES_LLM_KEY_FILE='<path to a mode 600 file holding the key>'
```

**A local command** (used when the endpoint variables are not set). Any command that reads the prompt on stdin and prints the reply:

```
export RIDDLES_AI_CMD='<cheap model command>'
export RIDDLES_AI_STRONG_CMD='<stronger model command>'   # optional, used for Tagalog, generate, rate
```

When `RIDDLES_PUBLIC_HOSTS` is set, the command backend is refused unless you also state that the command is a local model:

```
export RIDDLES_AI_CMD_LOCAL=1    # only if RIDDLES_AI_CMD runs a model on this machine
```

Without it the server will not start with `RIDDLES_AI_CMD`, so a missing or mistyped `RIDDLES_LLM_BASE` cannot silently send answers to a command that talks to a provider.

Both: `export RIDDLES_AI_DAILY_CAP=50` sets the cost units each token name may spend per UTC day (default 50). All tokens together are held to 5 times that value. A call is refused when what was spent plus the price estimated from the prompt length would reach the cap. A token without `answers:read` also has an hourly budget of 200 word-units per token name, shared by `check_text`, `find_duplicates`, edits, cast, wrong guesses, change proposals and chat messages: a call costs the larger of the number of distinct words in the texts it compares (one unit per 6 characters of a longer word) and the length of the whole text without separators at one unit per 6 characters (at least 1), so one call that tests many guesses, or letters spread out with spaces, costs many units. A chat reply is charged the same way. A call over what is left is refused and compares nothing. Texts are limited to 600 characters and chat messages to 2000. The admin token is exempt.

AI never changes a riddle by itself. `edit` and `rate` store a pending change that you accept or reject. `generate` creates drafts.

The two backends follow different rules (ADR 0005: a model provider is untrusted):

- **Local command** (`RIDDLES_AI_CMD`, `Ai(remote=False)`): the prompts are sent as they are. `rate`, `guesses` and the cast draft send the answer to this command, which runs on this machine.
- **Endpoint** (`RIDDLES_LLM_BASE`, `Ai(remote=True)`): a provider outside this machine never receives an answer or an alias. `rate`, `guesses` and the cast draft refuse before any call with "this feature needs the answer, so it only runs with a local model". Every other prompt (edit, translate, generate, chat) has the answer and aliases of every riddle replaced by `[hidden]` first, including the riddle text, the selection, the chat message, the history and the tool results (`Core.redact_for_model`). A riddle whose text names an answer is therefore still editable, but a proposed change may show `[hidden]` where the answer was. Check it before you accept.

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
- The server accepts only the Host names `localhost`, `127.0.0.1` and `[::1]`, plus the names in `RIDDLES_PUBLIC_HOSTS`. An `Origin` header must be same-origin, loopback or one of those names. Public use is set up in [Running behind a tunnel](#running-behind-a-tunnel). Until then, use loopback.
- `GET` and `DELETE` on `/mcp` return 405. Bodies are limited to 1 MB and must be `application/json`. Batches are refused.

## Running behind a tunnel

`serve` stays on loopback. A tunnel (for example Cloudflare Tunnel) connects to it from the same machine and carries a public hostname to it. The hosting choice is in `docs/decisions/0005-online-server.md` and the naming in `docs/deployment.md`. Placeholders only below:

```sh
export RIDDLES_PUBLIC_HOSTS='riddles.example.test'   # the Host names the tunnel forwards
export RIDDLES_TRUST_PROXY=1                          # only behind the tunnel, see below
python3 -m riddles serve --host 127.0.0.1 --port 8765
```

- `RIDDLES_PUBLIC_HOSTS`: comma-separated host names, read once at start. Trimmed and lower-cased. Exact match only: no scheme, no port, no wildcard. Empty or invalid entries are ignored. A `Host` header that is not loopback or listed gets 403.
- `RIDDLES_TRUST_PROXY=1`: the rate limits and the lockout use the address in `CF-Connecting-IP` when it is an IP address, otherwise the connecting address. The header is honoured only when the connecting address is loopback (the tunnel runs on the same host); from any other address it is ignored. Set it only when the tunnel is the only way in. Behind a tunnel every connection comes from `127.0.0.1` without it, so one lockout would block every visitor.
- Limits, per token unless noted. Over a limit the reply is 429 with `Retry-After` (seconds) and `{"error": {"code": "rate_limited", ...}}`:

| Limit | Value | Applies to |
|---|---|---|
| Requests | 120 per 60 s | REST API and `/mcp` |
| Leak checks | 30 per 60 s, in addition to the requests limit | `POST /api/v1/leak-check` and MCP `check_text_for_leaks` (both count together) |
| Failed sign-ins | 5 failed token checks within 5 min lock the client address out for 5 min | every route, including with a valid token (per client address, not per token) |

- Requests: a socket read timeout of 15 s, an overall deadline of 30 s from the first read to the end of the body (408 if the body is still arriving, otherwise the connection is closed), at most 64 connections served at once (more get an immediate 503), and bodies of at most 1 MB. A route that takes no body (every GET, `/`, `/ui/*`, `/healthz`) answers 400 to a non-zero `Content-Length` or any `Transfer-Encoding` without reading. The token and the limits are checked before the body is read. Responses carry `Cache-Control: no-store`, `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`. The app sends no `Strict-Transport-Security`; the edge must set it.
- `GET /healthz` needs no token and returns `{"status": "ok"}` and nothing else. Use it for the tunnel's health check. It is logged at debug level only.
- The web UI asks for the access token unless it is opened with the `#token=` fragment. The token is kept in `sessionStorage` only, is checked before it is kept, and is cleared by **Sign out** or by a 401.

## Backups and restore

`python3 -m riddles backup` copies the database to `<home>/backups/riddles-<UTC stamp>.db` (14 kept). To restore, stop `serve`, copy a backup over `<home>/riddles.db`, and start again. A scheduled backup is available through `launchd` or `cron` running the same command.

## Checks

`scripts/check.sh` is the single check. Answer safety is covered by `tests/test_riddles_core.py`, `tests/test_riddles_api.py`, `tests/test_riddles_mcp.py` and `tests/test_riddles_e2e.py`, which fail if a made-up answer shows up in any response meant for a token without `answers:read`.

## Limits worth knowing

- With the vault off, the answer guard is software, not a lock. With the vault on, the answers in `riddles.db` are ciphertext, but whoever has the passphrase (or a running `serve` and an admin token) can read them.
- `check_text_for_leaks` is charged per word against the hourly word budget (200 units) so it cannot be used to guess the answer. A token without `answers:read` gets only `ok` and a fixed message, no count and no positions.
- For a token without `answers:read`, text is never shown partly hidden. A riddle's line, theme, notes, each tag, a version's text and reason, a cast value, a wrong guess, a proposal's text and reason, an episode field and a chat message come back whole, or as `[message hidden: it contained protected text]` when the field names any riddle's answer, alias or old answer (substring match). There are no `[hidden]` marks, because a mark shows where a word matched. `q=`, `tag=` and `find_duplicates` skip riddles whose stored line, theme, notes or tags name any answer; duplicate similarity is rounded to 0.1.
- Every text such a token writes is charged to the 200-unit hourly word budget before it is stored: create (line, theme, notes, tags, reason), edit (fields and reason), cast, wrong guess, proposal (fields and reason), episode (every text field, about 1 to 8 units for a normal call) and chat message. A chat message that names a protected word gets the placeholder as its reply and the model is not called. A chat row is hidden or shown once, when it is written; reading it later does not test it against answers added since. See "Probing" in `docs/decisions/0005-online-server.md`.
- A token without `answers:read` has lifetime limits on what it can store, because stored text is shown back after being tested against every answer, so a long word list kept in it would keep testing the answers you add later. Per token name: at most 2000 units of stored free text (riddle line, theme, notes, tags, reasons, cast, wrong guesses, proposals, episode fields; not chat and not `check_text`), at most 50 answers and aliases added through creates and edits (each must have 3 letters or more), at most 10 tags on a riddle, and at most 20 riddles created per day. The answer and aliases of a create are charged to the hourly budget like any other text. When a limit is reached the call fails with "stored text quota reached" and the command to reset it: `python3 -m riddles token reset-quota NAME` (owner only; it prints a count). The residual risk: a write token can build a bounded stored word list, and it learns only about answers you add later. The quota bounds that list.
- Removing a wrong guess by its text is charged to the hourly budget and cannot remove a guess that is shown as hidden, so removing a hidden guess looks like removing one that is not there. Remove by id instead (`GET .../wrong-guesses?items=1` lists ids; `DELETE` takes `{"id": n}`); an id compares no text.
- The running server notices answers added by another process (the CLI `add`, `edit`, `import`): it checks SQLite's `data_version` on every read of its term cache and reloads when another connection has committed.
- A token without `answers:read` may set at most 10 aliases at once (in a proposal, a create or an edit) and have at most 20 open proposals. A proposed answer or alias hides nothing for others until the change is accepted.
- The decrypted answer list is kept in memory until an answer, alias, version or proposal changes or the vault is re-keyed, so a list of 300 riddles takes about 50 ms for a token without `answers:read`.
- The chat answers in one piece (no streaming yet).
