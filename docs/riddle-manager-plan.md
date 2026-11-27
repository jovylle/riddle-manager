# Riddle Manager: big plan

> Copied from the video repo plan on 2026-11-26 and amended here. This copy is the working plan. Where it differs from the original, the decisions below win. See `docs/decisions/0003-standalone-repo-and-stack.md`.

## Decisions (2026-11-26, all recommended options)

| # | Decision |
|---|---|
| Stack | Python, standard library only, package `riddles/` (no Node, Hono or React). `sqlite3`, `http.server`, a JSON-RPC stdio MCP server, plain HTML and JS UI. |
| Location | Its own repo, `lab/riddle-manager` (first built inside `lab-agent`, moved on 2026-11-27, ADR 0003). The database and backups live in `~/riddle-videos/manager/`, never in git. |
| AI model | Two backends in `riddles/backend.py`. Local: a headless CLI from `RIDDLES_AI_CMD` (default model) and `RIDDLES_AI_STRONG_CMD`, which may receive answers. Remote: an Anthropic Messages API endpoint from `RIDDLES_LLM_BASE` (ADR 0005), which never receives an answer or alias; answer-only features are refused there. A daily cost cap applies. Ollama on the MiniPc can be added later as another local backend. |
| Answers | Video-thread tokens never get `answers:read`. Guardrail now, optional encryption in phase 7. |
| Table | One `riddle` table with a `language` field (`tl`, `en`). |
| AI edits | Always a pending change that the user accepts or rejects. |
| UI | Plain HTML and JS on localhost only. The REST API is the boundary, so a React UI can replace it later. |
| MiniPc | Later. Streamable HTTP MCP is deferred. |
| Pushing | Local commits. Push and PR only after the owner says yes. |

Differences from the original text below: ignore the Node, Hono, Drizzle, Vite and Tailwind lines in section 4, the HTTP MCP transport in 4.4, and the "ASK" items in section 7 (all answered above). Phases 1 to 7 are unchanged.

Drafted 2026-11-26. Status: plan only, nothing built. Decisions marked **ASK** need the user before work starts.

## 1. Goal

One place to add, edit, organise and track horror riddles (Tagalog and English), with AI help for small edits and new riddles, a side chat, a REST API and an MCP server so video threads in this repo can read and update riddles without touching files by hand.

Done means:
- The user can create, edit, tag, approve and retire a riddle in a web UI.
- AI can tighten a line, translate it, rate difficulty, suggest wrong guesses, and generate a batch in the house style.
- A side chat panel can answer questions and edit the selected riddle (user approves each change).
- A video thread can call MCP tools to get the next approved riddle, its cast, and mark it used, without ever receiving the answer unless it asks for it.
- All 59 existing rows in `~/riddle-videos/answers.md`, the episode folders and the cast JSON files are imported with nothing lost.

## 2. What exists today (the migration source)

| Data | Where | Notes |
|---|---|---|
| Riddle line + answer | `~/riddle-videos/answers.md` (59 lines, table, ids `1..30`, `D01..D12`, `T01..T02`) | Answers are private. Never in a prompt, frame, sound or caption. |
| Episodes | `~/riddle-videos/episodes/NN/` (and `riddle/episodes/` in the repo): `image-prompt.txt`, `clip1/2-prompt.txt`, `caption.md`, `status.md`, `pack.md` | Shared with riddle threads and locks. |
| Cast (Teller, victim, location, palette, voice, view) | `formats/horror-riddle/cast-t-series.json`, `cast-e-series.json` | Used by `scripts/riddle_variety.py`. |
| Variety decks | `riddle/variety-bank.md`, `scripts/riddle_variety.py` | Camera, consequence, reaction decks. |
| Posting log | `docs/posted-log.md` | BrightBean queue results. |
| Config | `~/riddle-videos/config.json` | Flow accounts, workspaces. Not riddle data. Leave alone. |

Constraint from `AGENTS.md` and `FORMAT.md`: riddle threads and this repo share `~/riddle-videos/` and its locks. The manager must not move or rewrite those folders on day one.

## 3. Principles

1. **Answer safety first.** The answer is a separate, protected field. Default API and MCP responses omit it. A server-side leak check compares any prompt or caption with the answer and its aliases and returns pass or fail, without echoing the answer.
2. **Local first.** SQLite file, no cloud. Runs on this Mac, reachable from the MiniPc over the existing link when needed.
3. **One core, three doors.** REST, MCP and the CLI all call the same core functions. No logic lives in the UI or in a transport.
4. **AI proposes, user approves.** AI never overwrites a riddle. It returns a diff the user accepts or rejects. Every change is versioned.
5. **Additive migration.** Import first, keep `answers.md` working as a generated export until the threads and skills are moved over.
6. **No publishing.** The manager tracks posting state. It never posts.

## 4. Architecture

```
React UI (Vite)  ──┐
REST /api/v1     ──┼──►  riddle-core (TypeScript)  ──►  SQLite riddles.db
MCP (stdio+HTTP) ──┤            │
CLI `riddle ...` ──┘            └──►  AI provider (interface)
```

Proposed stack (recommendation, **ASK** if you prefer Python):
- Node 26 + TypeScript, Hono for REST, official MCP TypeScript SDK, `better-sqlite3` + Drizzle, React + Vite + Tailwind for the UI, Vitest for tests.
- Why Node: one language for UI, API and MCP, and the MCP SDK is first class. The existing Python scripts (`riddle_variety.py`, `audio_report.py`) stay as they are and are called through the CLI or MCP tools.
- Location: `apps/riddle-manager/` in this repo. Code is committed. The database and backups live in `~/riddle-videos/manager/` and are never committed.

### 4.1 Data model

- `riddle`: id, code (`T01`, `D01`, `E07`, episode number), language, text, answer, answer_aliases[], difficulty 1-5, tags[], theme, status (`draft`, `approved`, `in_production`, `used`, `retired`), source (`user`, `ai`, `import`), notes, created/updated.
- `riddle_version`: riddle_id, text, answer, author (`user` or `ai:<model>`), reason, timestamp. Written on every change.
- `cast`: riddle_id, loc, palette, victim, victim_short, teller, teller_short, mouth, voice, view. Same fields as the cast JSON, so `riddle_variety.py` can read an export unchanged.
- `episode`: riddle_id, number, project slug, language, clip prompt paths, flow account, credits spent, final path, posted_at, platforms. No media stored, only paths.
- `wrong_guess`: riddle_id, text. Checked against the answer on insert.
- `leak_check`: target (file or text hash), riddle_id, result, matched_term_count, timestamp. Does not store the matched term.
- `chat_session` and `chat_message` for the side chat, plus `ai_run` (model, tokens, cost) for spend tracking.

### 4.2 Answer protection

- Fields are scoped: `riddles:read`, `riddles:write`, `answers:read`, `ai:use`, `episodes:write`.
- REST and MCP tokens carry scopes. Video threads get a token without `answers:read`.
- Tool `check_text_for_leaks(riddle_id, text)` returns `{ok, hits}` with hits as positions, never the term.
- The UI shows answers behind a reveal toggle.
- AI calls that need the answer (difficulty rating, wrong guesses) run server side. Their output is filtered so the answer text is never in a response to a token without `answers:read`.

### 4.3 REST API (`/api/v1`)

- `GET/POST /riddles`, `GET/PATCH/DELETE /riddles/:id` (soft delete), `GET /riddles/:id/versions`, `POST /riddles/:id/restore/:versionId`
- `GET /riddles/next?language=&status=approved`
- `PUT /riddles/:id/cast`, `GET /riddles/:id/export` (prompt-safe: line, cast, no answer)
- `POST /riddles/:id/episode`, `PATCH /episodes/:id` (status, spend, paths, posted)
- `POST /leak-check`
- `POST /ai/edit`, `POST /ai/generate`, `POST /ai/rate`, `POST /ai/guesses`, `POST /ai/cast`
- `POST /chat` (streaming), `GET /chat/sessions`
- `POST /import`, `GET /export/answers-md`, `GET /export/cast-json`
- OpenAPI spec generated from the route schemas.

### 4.4 MCP tools (same core, names stable)

`list_riddles`, `get_riddle`, `create_riddle`, `update_riddle`, `next_riddle`, `set_status`, `get_cast`, `set_cast`, `check_text_for_leaks`, `record_episode`, `mark_posted`, `suggest_edit`, `generate_riddles`, `find_duplicates`, `get_answer` (needs `answers:read`, off by default).

Transports: stdio for T3 and Kiro threads on this Mac, streamable HTTP with bearer token for the MiniPc. Registered through `.kiro/settings/mcp.json` only when the user says so.

### 4.5 AI layer

Provider interface (`complete`, `stream`, `toolCall`) so the model can change without touching features. Prompts live in `apps/riddle-manager/prompts/` and carry the house rules (surreal horror, Tagalog bugtong form, no gore, no hanging, answer never named in the line).

Features:
1. **Inline edit**: select text, pick tighten / simpler / scarier / more poetic / translate. Returns a diff.
2. **Generate**: N riddles from a theme or a list of answers, language, difficulty. Output lands as `draft`, `source=ai`.
3. **Checks on every save**: answer named in the line, near duplicate of an existing riddle (fuzzy now, embeddings later), line too long for a spoken window (Veo speech runs 6 to 7 s, `FORMAT.md`), banned imagery.
4. **Rate**: difficulty, and whether the riddle can be guessed in under 5 s.
5. **Wrong guesses**: plausible wrong answers for the victim line, never the answer.
6. **Cast draft**: Teller, victim, location, palette, view, written so nothing resembles the answer's shape.
7. **Side chat**: docked panel that knows the selected riddle and the current filter. It calls the same tools as MCP (search, edit, rate, generate). Edits appear as pending changes the user accepts.

**ASK: which model.** Options:
- A. Anthropic API key (best Tagalog quality, new domain, needs ASOC check under `~/.agents/network-security-rules.md`).
- B. Kiro or Claude through a headless CLI (no new domain, uses the shared credit pool).
- C. Ollama on the MiniPc (free, weaker Tagalog, matches the "experiments go to the MiniPc" rule).
Recommendation: build the interface first, start with B, add C for cheap bulk generation.

### 4.6 UI

- Table view: code, line (truncated), language, status, difficulty, tags, episode, with filters and search. Answer column hidden by default.
- Detail view: line editor with AI toolbar, answer (reveal), aliases, wrong guesses, cast form, version history with restore, episode and posting block, leak check button.
- Side chat dock, collapsible.
- Batch review screen for AI generated drafts (accept, edit, reject).
- Import and export page.

### 4.7 Bridge to the video pipeline

- `riddle export-cast` writes the cast JSON that `riddle_variety.py` reads, so that script needs no change.
- `riddle export-answers-md` regenerates `~/riddle-videos/answers.md` so existing skills keep working during the move.
- `riddle new-project <code>` calls `scripts/new-project.sh <slug> horror-riddle` and links the episode record.
- Later: update the riddle skills (`riddle-video-t3-runbook`, `horror-riddle-video`) to call MCP instead of reading `answers.md`. Not before the manager is trusted.

## 5. Phases

| Phase | Output | Done when |
|---|---|---|
| 0. Decisions | This plan approved, the three **ASK** items answered | User says go |
| 1. Core and import | SQLite schema, importers for `answers.md`, cast JSON, episode folders, CLI, tests | Import is idempotent, 59 riddles match `answers.md` row for row, export round trips |
| 2. REST and UI | API with OpenAPI, table and detail UI, versions, leak check | User can add and edit a riddle in the browser |
| 3. MCP | stdio and HTTP server, scoped tokens, tool tests | A video thread can fetch the next approved riddle and record an episode, with no answer in the output |
| 4. AI features | Provider interface, inline edit, generate, rate, guesses, checks | A generated batch of 10 lands as drafts with checks run |
| 5. Side chat | Streaming chat with tools and pending-change approval | Chat can find and propose an edit, user accepts it |
| 6. Pipeline bridge | Exports, `new-project`, episode and posting tracking, skill updates | One full episode runs from the manager to `final.mp4` |
| 7. Hardening | Backups (daily copy), auth, error log, docs, `check-machine.sh` entry | Restore from backup tested |

Rough order of effort: phases 1 to 3 are the useful core (about the first working version). Phases 4 and 5 add the AI. Phase 6 is where it pays off in the video flow.

## 6. Risks

| Risk | Handling |
|---|---|
| Answer leaks into a prompt or MCP output | Scopes, server-side leak check, tests that fail the build if an answer appears in a default response. |
| Shared folder and locks with riddle threads | Manager reads `~/riddle-videos/` and writes only its own `manager/` folder until phase 6. |
| AI makes riddles that are too easy, too long or gory | Save-time checks plus house-rule prompts, and every AI output is a draft. |
| Weak Tagalog from a cheap model | Per-feature model setting, rate with a stronger model, user is the final judge. |
| Network rules on this laptop | No new domain without the user's yes. Model choice goes through that check. |
| Scope growth | UI polish, embeddings and publishing stay out until phases 1 to 3 are used for real. |

## 7. Open questions (**ASK**)

1. Repo location: `apps/riddle-manager/` inside this repo (recommended), or its own private repo under jovylle?
2. AI model: A, B or C above?
3. Should MCP tokens used by video threads ever get `answers:read`? Recommended no, and the leak check covers the need.
4. Stack: Node and React as proposed, or Python (FastAPI) to match the existing scripts?
5. One riddle table with a language field (recommended) or separate Tagalog and English series?

## 8. How the build would be delegated

Per the standing orchestrator rule, the orchestrator writes the specs and reviews. Bounded work goes to workers: phase 1 importers and tests, the REST layer, the UI screens, the MCP server. The AI prompts and the answer-safety tests stay with the orchestrator because those are the highest risk.
