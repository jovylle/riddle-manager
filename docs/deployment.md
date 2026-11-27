# Deployment

How the online server is laid out and named. ADR 0005 holds the reasons. The real hostnames, machines and token names are kept in a private inventory outside git (`$RIDDLES_HOME/ops/INVENTORY.md`). This file uses placeholders.

## Shape

```
client (harness or browser)
  -> Cloudflare edge (Access: login or service token)
  -> tunnel (outbound only)
  -> host, 127.0.0.1:<port>   (riddles serve)
```

## Naming convention

| Thing | Name |
|---|---|
| Public hostname | `riddles.<your-domain>` |
| Tunnel | `riddle-manager` |
| Access application | `Riddle Manager` |
| Access service tokens | `riddles-mcp-<client>`, one per client |
| App bearer tokens | `<client>-<scope>`, one per client |
| Server service | `riddle-manager.service` |
| Tunnel service | `cloudflared-riddle-manager.service` |
| Linux user | `riddles` (no shell, no sudo) |
| Code, data, environment | `/opt/riddle-manager`, `/var/lib/riddle-manager`, `/etc/riddle-manager/env` (mode 600) |

## Rules

- The server listens on loopback only. The tunnel is the only way in.
- The vault passphrase is never in a file or the environment. It is typed at the terminal after each restart.
- The model provider key and the tunnel token live only in `/etc/riddle-manager/env`.
- A client needs two credentials: an Access service token (or your login) and an app bearer token.
- Keep the private inventory current in the same sitting as any change.
