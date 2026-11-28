# Connecting an agent harness to the Riddle Manager

Use this to connect any MCP-capable agent (Claude Code, Kiro, T3, or another) to the riddle server. Real values are never written here. Replace each `<placeholder>` with your own.

## What you need

| Value | Where it comes from |
|---|---|
| Server URL | `https://<your-hostname>/mcp` |
| Access service token (ID and secret) | Cloudflare Zero Trust, Access, Service credentials. One token per harness. |
| App token | Created on the server with `python3 -m riddles token create`. One token per harness. |

Choose the app token by job:

- **Posting agent** (reads riddles, records episodes, marks posts): scopes `riddles:read` and `episodes:write`. It cannot read answers.
- **Editing agent** (also creates and changes riddles, and uses AI): scopes `riddles:read`, `riddles:write`, `ai:use`, `episodes:write`. It still cannot read answers.

No agent gets `answers:read`. Keep that scope for the owner's admin tools only.

## Connect

Claude Code example (fill in your values):

```
claude mcp add --transport http riddles https://<your-hostname>/mcp \
  --header "CF-Access-Client-Id: <ACCESS_CLIENT_ID>" \
  --header "CF-Access-Client-Secret: <ACCESS_CLIENT_SECRET>" \
  --header "Authorization: Bearer <APP_TOKEN>"
```

The harness stores these headers in its own config as plain text. Keep that file private and never commit it.

For other harnesses, set the same three headers on the MCP server entry: the two Access headers and `Authorization: Bearer <APP_TOKEN>`.

## Check the connection

1. Ask the agent to list the riddle tools. You should see 10 tools for a posting token, or 16 for an editing token.
2. Ask it for one approved riddle in English. It should return a riddle line and no answer.
3. Ask it for the answer of that riddle. It should be refused.

## Rules to give the agent

- Create new riddles as `draft`, never `approved`.
- Run `find_duplicates` before every `create_riddle`.
- Give a short `reason` on every `update_riddle`.
- Never ask for, guess, or try to read an answer.
- Call `mark_posted` only after the post is live.
- If a call says rate-limited or quota exceeded, stop and report it. Do not retry in a loop.

## Tools

Read: `list_riddles`, `get_riddle`, `next_riddle`, `get_cast`, `get_prompt_safe_riddle`, `find_duplicates`, `check_text_for_leaks`, `list_episodes`.

Write (editing token): `create_riddle`, `update_riddle`, `set_status`, `set_cast`, `suggest_edit`, `generate_riddles`.

Posting: `record_episode`, `mark_posted`.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| HTTP 403 before the server answers | The client sent a default user agent (Python's `urllib`, for example). Set a normal user agent, such as `riddle-agent/1`. |
| HTTP 401 | Wrong or missing app token, or an Access header is missing. |
| HTTP 429 | Rate limit or lockout. Wait for `Retry-After` and do not retry in a loop. |
| A riddle comes back nested under `riddle` | This is the normal reply shape. Read the riddle from that key. |
| "Quota" or "budget" error on writes | The token used up its stored-text or word budget. The owner can reset it with `python3 -m riddles token reset-quota <name>`. |

## Never

- Put a token, a secret, or an answer into the repo, a commit, a log, or a chat.
- Share one harness's token with another harness.
