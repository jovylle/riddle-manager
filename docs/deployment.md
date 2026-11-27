# Deployment

How the online server is laid out and named. ADR 0005 holds the reasons. The real hostnames, machines and token names are kept in a private inventory outside git (`$RIDDLES_HOME/ops/INVENTORY.md`). This file uses placeholders.

## Shape

```
client (harness or browser)
  -> Cloudflare edge (Access: login or service token)
  -> tunnel (outbound only)
  -> host, 127.0.0.1:<port>   (riddles serve)
```

A client needs two credentials: an Access service token (headers `CF-Access-Client-Id` and `CF-Access-Client-Secret`) or your Access login, and an app bearer token.

## Naming convention

| Thing | Name |
|---|---|
| Public hostname | `riddles.<your-domain>` |
| Tunnel | `riddle-manager` |
| Access application | `riddles` |
| Access policies | one Allow policy for your email, one Service Auth policy for the service tokens |
| Access service tokens | `riddles-mcp-<client>`, one per client |
| App bearer tokens | `<client>-<scope>`, one per client |
| Tunnel service | `cloudflared-riddle-manager.service` (runs as `riddles`, reads `--token-file`) |
| Server | a `tmux` session `riddle-manager` owned by `riddles`, started with `sudo riddle-manager-unlock` |
| Linux user | `riddles` (password locked, no sudo) |
| Code, data, environment | `/opt/riddle-manager`, `/var/lib/riddle-manager`, `/etc/riddle-manager/env` (mode 640, group `riddles`) |

## Environment file

```
RIDDLES_HOME=/var/lib/riddle-manager
RIDDLES_PUBLIC_HOSTS=riddles.<your-domain>
RIDDLES_TRUST_PROXY=1
RIDDLES_LLM_BASE=...   RIDDLES_LLM_MODEL=...   RIDDLES_LLM_HOSTS=...   RIDDLES_LLM_KEY_FILE=/etc/riddle-manager/key
```

With `RIDDLES_PUBLIC_HOSTS` set, `serve` makes no UI login token (create one with `riddles token create`), and `RIDDLES_AI_CMD` is refused unless `RIDDLES_AI_CMD_LOCAL=1` says the command is a local model, so a mistyped `RIDDLES_LLM_BASE` cannot fall back to a command that sees answers.

`RIDDLES_TRUST_PROXY=1` is required behind the tunnel. Without it every request comes from loopback, so one client that fails five times would lock out everyone.

## Rules

- The server listens on loopback only. The tunnel is the only way in.
- The server is not a systemd service, because the vault passphrase is typed at a terminal after each restart. It is never in a file or the environment.
- The model provider key and the tunnel token live only under `/etc/riddle-manager/`.
- Keep the private inventory current in the same sitting as any change.

## Checked end to end

A test through the tunnel on a throwaway database confirmed: a request with no credentials is stopped at the edge; with an Access token but no app token the server answers 401; a token without `answers:read` lists no answer tool, cannot call it, and never receives the fixture answer.
