# 0005. Run the manager as an online server (tunnel, Access, provider-agnostic chat model)

Status: proposed, 2026-11-27. Hosting details wait for the owner's answers (host, domain).

Goal: local agents reach the manager through MCP over the internet, and the web UI has an online chat. Cost must stay near zero. The project is also practice for real AI enablement, so the design copies how a company would do it.

Decision:
- Keep the Python `serve` process as the only server (ADR 0002 holds). It runs on one small host (a $2.50 VPS or the MiniPc). The host opens no inbound port. A Cloudflare Tunnel (`cloudflared`, outbound only) publishes it.
- Cloudflare Access sits in front: a login for the owner on the web UI, a service token for each MCP client. The app's own scoped bearer tokens stay as a second layer. A request needs both.
- `riddles/remote.py` accepts `https` URLs only for non-loopback hosts, and only hosts in an allow-list (`RIDDLES_REMOTE_HOSTS`). The `RIDDLES_ALLOW_REMOTE_HOST=1` switch is removed. Loopback `http` stays for local use.
- The online chat calls a model through a provider-agnostic adapter that speaks the Anthropic Messages API (`POST {base}/v1/messages`). Base URL, model and key come from the server's environment (`RIDDLES_LLM_BASE`, `RIDDLES_LLM_MODEL`, `RIDDLES_LLM_KEY`). The base host must be in an allow-list. Today the owner points it at DeepSeek v4.1 Flash through its Claude-compatible endpoint. Real Claude later is a config change. Standard library only (`urllib`).
- A model provider is untrusted. The server removes answers, aliases and text containing them before any text leaves for the provider. The online chat and the online MCP tools never get `answers:read`. Answers are readable only from a local terminal.
- The vault passphrase lives only in the memory of the `serve` process, typed at a terminal prompt (for example over SSH) after each restart. It is never in a file, argument, log or chat.
- Limits: a per-token request and token cap per day, and rate limits on the leak check, which could otherwise act as a probing oracle for answers. The provider key and the tunnel token are secrets in the host environment only.
- Everything is reversible: stopping `cloudflared` takes the service offline, and the same server and tunnel config can move to another host.

Alternatives rejected:
- Worker plus D1 plus Workers AI (TypeScript). Breaks the standard-library rule, puts private answers on the platform's storage, and the free daily caps are tight.
- Hybrid with a Worker front. Kept as a later option for edge rate limits and the chat page, not needed first.

Consequences:
- Free except the host (about $2.50 a month) and a domain (about $10 a year). A Quick Tunnel (`trycloudflare.com`) works with no domain, but it has no Access, an unstable URL and no uptime guarantee, so it is for testing only.
- The public repo shows the whole design. Nothing in it is secret; the strength is in the passphrase, the tokens and the Access policy.
- The vault must be unlocked by hand after every restart, so the service is not self-healing.
- The model provider sees riddle text, with answers removed. Pick a provider accordingly.
