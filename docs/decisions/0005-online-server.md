# 0005. Run the manager as an online server: one database, one API, one MCP, any client

Status: proposed, 2026-11-27. The hosting services (host, tunnel, domain, model provider) are chosen later and recorded in a follow-up ADR.

Goal: the riddle database sits behind one REST API and one MCP surface. Any AI tab or agent harness connects to it. The online chat interface is one client. A user's own Claude Code on their computer is another. The project is also practice for real AI enablement, so the design copies how a company would do it. Cost stays as close to free as possible.

Decision:
- One server: the Python `serve` process (ADR 0002 holds). It is the only door to the database. It runs on one small host and opens no inbound port; a tunnel publishes it. Which host and tunnel are not decided here.
- Every client uses the same API and the same MCP tools with the same scoped bearer tokens. The online chat has no private shortcut into the database. The rule "no `answers:read` online" therefore applies to every client the same way.
- MCP has two transports. The stdio bridge (`python3 -m riddles mcp` with `RIDDLES_API_URL` and a token) already works. A new HTTP endpoint `/mcp` on the server lets a harness connect with a URL and a token and nothing installed. Both transports expose the same tools, hidden by scope.
- One token per client and per user, issued by the owner, each with its own scopes, each revocable alone. There is no user table for now: a user is a set of tokens.
- Two layers of auth: an edge layer in front of the server (identity or service token, chosen with the hosting) and the app's own scoped bearer token. A request needs both.
- `riddles/remote.py` accepts `https` only for non-loopback hosts, and only hosts listed in `RIDDLES_REMOTE_HOSTS`. Plain `http` is for loopback only. The `RIDDLES_ALLOW_REMOTE_HOST=1` switch is removed. (Done.)
- The online chat is the only component that calls a model provider. The server holds the key (`RIDDLES_LLM_KEY`) and never sends it to a client. The adapter speaks the Anthropic Messages API (`POST {base}/v1/messages`), with `RIDDLES_LLM_BASE` and `RIDDLES_LLM_MODEL` from the environment, and the base host must be allow-listed. The owner can point it at DeepSeek v4.1 Flash through its Claude-compatible endpoint today and at Claude later with no code change. Standard library only (`urllib`). No local model. A user's own harness uses its own model; the manager gives it tools and data only.
- A model provider is untrusted. Before any text leaves for it, the server removes answers, aliases and text containing them. No online client gets `answers:read`. Answers are readable only from a local terminal.
- The vault passphrase lives only in the memory of the `serve` process, typed at a terminal prompt after each restart. It is never in a file, argument, log or chat.
- Limits: a per-token daily request and token cap, and rate limits on the leak check, which could otherwise act as a probing oracle for answers.
- Everything is reversible: stopping the tunnel takes the service offline, and the same server can move to another host.

Alternatives rejected:
- Worker plus D1 plus Workers AI (TypeScript). Breaks the standard-library rule, puts private answers on the platform's storage, and the free daily caps are tight.
- A chat component with its own data access. It would need its own answer redaction and its own tokens, and every new client would repeat that work.

Consequences:
- The public repo shows the whole design. Nothing in it is secret; the strength is in the passphrase, the tokens and the edge policy.
- The vault is unlocked by hand after every restart, so the service does not heal itself.
- The model provider sees riddle text with answers removed. Pick a provider accordingly.
- Hosting cost is a separate decision (a small VPS or the MiniPc, plus a domain or a test-only quick tunnel).

Probing (added 2026-11-28, after four independent reviews):

A token without `answers:read` can learn something about the answers from any place where the output depends on them. Three rules close the whole class; `riddles/core.py` is where they are kept.
- A. Text is never shown partly hidden. If any term (any riddle's answer, alias or old answer) matches a stored free-text field, the whole field is replaced by `MESSAGE_HIDDEN`. There are no `[hidden]` marks, because a mark shows where a word matched. A proposed answer or alias counts as a term only after it is accepted.
- B. Every write of free text by such a token is charged to the word budget before it is stored or compared: riddle fields, tags and reasons (create and edit), cast, wrong guesses, proposals (fields and reason), episode fields and chat messages. The budget is 200 units per token name per hour; one unit buys one word of up to 6 characters, and a longer word costs more. A text over 600 characters (2000 for chat) is refused. A normal episode call costs 1 to 8 units.
- C. What the caller sees about text it wrote may depend on a secret only through that placeholder, and each such bit was paid for under B. A chat row is decided once, when it is written (`decided` in migration 7), so reading it again cannot test answers added later. When a chat message hits a term the model is not called.

Fifth review (2026-11-28):
- The term cache is checked against SQLite's `PRAGMA data_version` on every read, besides the local write counter, so a commit by another connection (the CLI, a second process) is noticed and the terms are loaded again. If the check fails the cache counts as empty. The normalised forms kept in `leak` are dropped with it and on every re-key.
- Stored text keeps re-testing every future answer for free (rule A re-checks it on every read), so the library of stored text is bounded for life per token name without `answers:read`: `STORED_UNITS_CAP` = 2000 units across riddle fields, tags, reasons, cast, wrong guesses, proposals and episodes (not chat, not `check_text`, not the hourly probes), at most 10 tags per riddle, at most 50 answers and aliases added (`MAX_TERMS_PER_PRINCIPAL`, each at least 3 letters) and at most 20 riddles created per day (`created_by`, migration 8). The counters live in `stored_quota`; the owner clears one with `python3 -m riddles token reset-quota NAME`. The answer and aliases of a create are charged to the hourly budget too.
- Residual risk, accepted: a write token can build a bounded stored word list, and it learns only about answers the owner adds later (one bit per list item, once the item is hidden). The quota bounds the list, the hourly budget bounds the rate, and the owner can reset or revoke the token.
- Removing a wrong guess by text is a probe: it is charged first and cannot remove a guess shown as hidden, so it looks the same as removing an absent one. Removal by id compares nothing and is preferred.
- A chat session title for such a caller is MESSAGE_HIDDEN whole when the message names any term, a stored proposal's included (never a '[hidden]' mark), and the model is not called for a message that redaction against all terms, proposals included, would change.

Sixth review (2026-11-28):
- A chat row of a caller without answers:read is stored as `MESSAGE_HIDDEN` when any term, a proposal's included, matches it, and a prompt never carries a '[hidden]' mark: a history row, a selected riddle line or a tool result that redaction would change goes to the model as `MESSAGE_HIDDEN` whole.
- The daily create cap is counted inside the transaction that inserts the riddle (the early check only saves the charge), so parallel creates cannot all pass at one below the cap.
- `propose_change` applies the same 3-letter minimum as create and edit to an answer or alias from a caller without answers:read, so a proposal cannot put a one- or two-letter term into the redaction.

Limits that keep the term list honest: at most 10 aliases at once and 20 open proposals per token name. The decrypted term list is kept in memory and dropped on a write that can change it, so one call does not decrypt everything again. The owner's token (with `answers:read`) is exempt from all of this.

Build order:
1. Done: https client with a host allow-list.
2. HTTP MCP endpoint, per-client token handling, and the chat interface as a plain API client.
3. Provider adapter for the Claude API, the chat, and the daily caps.
4. Deploy scripts and docs for the chosen host, end-to-end tests with a real MCP client, and an independent security review.
