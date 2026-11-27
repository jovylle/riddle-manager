"use strict";
/* Riddle Manager single-page UI. Plain DOM only: every server value is written with textContent
   or setAttribute, never as markup. The answer lives in memory and is rendered only after Reveal.
   Nothing is kept in local storage or in the URL; the token lives in sessionStorage. */

const STATUSES = ["draft", "approved", "in_production", "used", "retired"];
const LANGS = [["tl", "Tagalog (tl)"], ["en", "English (en)"]];
const CAST_KEYS = ["line", "loc", "pal", "victim", "vshort", "teller", "tshort", "mouth", "voice", "view"];
const AI_EDIT_ACTIONS = ["tighten", "simpler", "scarier", "poetic"];
const PAGE = 25;
const WORDS_PER_SECOND = 2.4;
const TOKEN_KEY = "riddleManagerToken";

const state = {
  token: "",
  view: "riddles",
  dockOpen: false,
  aiOff: false,
  offset: 0,
  total: 0,
  rows: [],
  riddle: null,
  revealed: false,
  chat: { sessionId: null },
};
let chatNode = null;
let filterTimer = 0;

const $ = (selector) => document.querySelector(selector);

class UiError extends Error {
  constructor(code, message, status = 0) {
    super(message);
    this.code = code;
    this.status = status;
  }
}

/* ---- DOM helpers ------------------------------------------------------------------------- */

function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  const late = [];
  for (const [key, val] of Object.entries(props || {})) {
    if (val === undefined || val === null || val === false) continue;
    if (key === "on") for (const [ev, fn] of Object.entries(val)) el.addEventListener(ev, fn);
    else if (key === "text") el.textContent = String(val);
    else if (key === "value" || key === "disabled" || key === "hidden") late.push([key, val]);
    else el.setAttribute(key, val === true ? "" : String(val));
  }
  const nodes = kids.flat().filter((k) => k !== undefined && k !== null && k !== false);
  el.append(...nodes.map((k) => (k instanceof Node ? k : document.createTextNode(String(k)))));
  for (const [key, val] of late) el[key] = val;
  return el;
}
function btn(label, onClick, kind = "", ai = false) {
  return h("button", {
    type: "button",
    class: kind,
    text: label,
    "data-ai": ai ? "" : undefined,
    disabled: ai && state.aiOff,
    on: { click: onClick },
  });
}
function select(pairs, current, id) {
  return h("select", { id, value: current }, pairs.map(([v, t]) => h("option", { value: v, text: t })));
}
function field(labelText, control) {
  return h("label", { class: "field" }, h("span", { text: labelText }), control);
}

function badge(text, kind = "") {
  return h("span", { class: "badge " + kind, text });
}

function section(title, ...kids) {
  return h("section", { class: "block" }, h("h3", { text: title }), ...kids);
}

function notify(message, kind = "info") {
  const el = $("#status");
  el.className = "status " + kind;
  el.textContent = message;
}

/* ---- errors, busy state ------------------------------------------------------------------ */

function setAiOff() {
  state.aiOff = true;
  for (const el of document.querySelectorAll("[data-ai]")) el.disabled = true;
}

function report(err) {
  if (err.code === "ai_not_configured") {
    if (!state.aiOff) notify("AI is not configured", "error");
    setAiOff();
    return;
  }
  notify(err.message || "Something went wrong.", "error");
}

const aiLocked = (el) => state.aiOff && el.hasAttribute("data-ai");

/* Runs one user action: disables its control while it works and reports any error in #status. */
async function run(fn, button) {
  if (button) button.disabled = true;
  try {
    return await fn();
  } catch (err) {
    report(err);
    return undefined;
  } finally {
    if (button) button.disabled = aiLocked(button);
  }
}

/* ---- auth and the one API helper ---------------------------------------------------------- */

function initToken() {
  const match = /(?:^#|&)token=([^&]+)/.exec(window.location.hash);
  if (match) {
    sessionStorage.setItem(TOKEN_KEY, decodeURIComponent(match[1]));
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
  }
  return sessionStorage.getItem(TOKEN_KEY) || "";
}

/* Back to the sign-in screen. Used by a 401, by Sign out and at start-up without a token. */
function showAuth(message, kind = "info") {
  state.token = "";
  sessionStorage.removeItem(TOKEN_KEY);
  $("#app").hidden = true;
  $("#auth").hidden = false;
  $("#btn-signout").hidden = true;
  $("#auth-token").value = "";
  $("#stats").replaceChildren();
  notify(message, kind);
}

/* The token is checked with one authenticated read before it is kept. A rejected token is never stored. */
async function onAuthSubmit(ev) {
  ev.preventDefault();
  const token = $("#auth-token").value.trim();
  if (!token) {
    notify("Enter your access token.", "error");
    return;
  }
  state.token = token;
  try {
    await api("GET", "/api/v1/me");
  } catch (err) {
    state.token = "";
    if (err.status !== 401) report(err);
    return;
  }
  sessionStorage.setItem(TOKEN_KEY, token);
  run(boot);
}

/* api(method, template, {vars, query, body}). Templates use {name} placeholders, filled and URL-encoded. */
async function api(method, template, opts = {}) {
  let path = template;
  for (const [key, val] of Object.entries(opts.vars || {})) {
    path = path.replace("{" + key + "}", encodeURIComponent(String(val)));
  }
  const qs = new URLSearchParams();
  for (const [key, val] of Object.entries(opts.query || {})) {
    if (val !== "" && val !== null && val !== undefined) qs.set(key, String(val));
  }
  const url = qs.toString() ? path + "?" + qs.toString() : path;
  const init = { method, headers: { Authorization: "Bearer " + state.token }, cache: "no-store" };
  if (opts.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.body);
  }
  let res;
  try {
    res = await fetch(url, init);
  } catch (_err) {
    throw new UiError("network", "Cannot reach the Riddle Manager server.");
  }
  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch (_err) {
    data = null;
  }
  if (res.status === 401) {
    showAuth("Token rejected. Sign in again to continue.", "error");
    throw new UiError("unauthorized", "Token rejected.", 401);
  }
  if (!res.ok) {
    const info = (data && data.error) || {};
    throw new UiError(info.code || "http_" + res.status, info.message || res.statusText || "Request failed.", res.status);
  }
  return data;
}

async function boot() {
  $("#auth").hidden = true;
  $("#app").hidden = false;
  $("#btn-signout").hidden = false;
  await run(loadStats);
  await run(loadRiddles);
  await run(loadSessions);
}

/* ---- header: stats, backup, import -------------------------------------------------------- */

async function loadStats() {
  const data = await api("GET", "/api/v1/stats");
  const counts = data.by_status || {};
  $("#stats").replaceChildren(...STATUSES.flatMap((s) => [
    h("dt", { text: s.replace("_", " ") }),
    h("dd", { text: String(counts[s] || 0) }),
  ]));
  $("#spend").textContent = Number(data.ai_spend_today || 0).toFixed(2);
}

async function backup() {
  const out = await api("POST", "/api/v1/backup");
  notify(`Backup saved${out && out.path ? " to " + out.path : ""}.`);
}

async function importAll() {
  const counts = await api("POST", "/api/v1/import");
  const parts = Object.entries(counts || {}).map(([k, v]) => `${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`);
  notify(`Import finished. ${parts.join("; ") || "no counts returned"}`);
  await loadStats();
  await loadRiddles();
}

/* ---- riddles table ----------------------------------------------------------------------- */

function riddleQuery() {
  return {
    language: $("#f-language").value,
    status: $("#f-status").value,
    tag: $("#f-tag").value.trim(),
    q: $("#f-q").value.trim(),
    limit: PAGE,
    offset: state.offset,
  };
}

function setPager(busy) {
  $("#btn-prev").disabled = busy || state.offset === 0;
  $("#btn-next").disabled = busy || state.offset + PAGE >= state.total;
}

async function loadRiddles() {
  setPager(true);
  try {
    const data = await api("GET", "/api/v1/riddles", { query: riddleQuery() });
    state.rows = data.items;
    state.total = data.total;
    renderRows();
    const last = Math.min(state.offset + PAGE, state.total);
    $("#page-info").textContent = state.total ? `${state.offset + 1} to ${last} of ${state.total}` : "No riddles";
  } finally {
    setPager(false);
  }
}

function filtersChanged(delay) {
  clearTimeout(filterTimer);
  filterTimer = setTimeout(() => {
    state.offset = 0;
    run(loadRiddles);
  }, delay);
}

function turnPage(step) {
  state.offset = Math.max(0, state.offset + step * PAGE);
  return run(loadRiddles);
}

function renderRows() {
  const empty = h("tr", {}, h("td", { colspan: "6", text: "No riddles match these filters." }));
  $("#riddle-rows").replaceChildren(...(state.rows.length ? state.rows.map(riddleRow) : [empty]));
}

function riddleRow(r) {
  const open = () => run(() => selectRiddle(r.id));
  const current = state.riddle && state.riddle.id === r.id;
  return h("tr", {
    tabindex: "0",
    class: current ? "selected" : null,
    on: { click: open, keydown: (ev) => { if (ev.key === "Enter") open(); } },
  },
    h("td", { text: r.code }),
    h("td", { class: "line", title: r.text, text: r.text }),
    h("td", { text: r.language }),
    h("td", {}, badge(r.status, "status-" + r.status)),
    h("td", { text: r.difficulty ?? "" }),
    h("td", { text: r.tags.join(", ") }));
}

/* ---- detail panel ------------------------------------------------------------------------ */

function setDetail(nodes) {
  const panel = $("#detail");
  panel.replaceChildren(...nodes);
  panel.hidden = state.view !== "riddles" || nodes.length === 0;
}

function closeDetail() {
  state.riddle = null;
  state.revealed = false;
  setDetail([]);
  renderRows();
}

async function selectRiddle(id) {
  const riddle = await api("GET", "/api/v1/riddles/{ref}", { vars: { ref: id }, query: { include_deleted: "1" } });
  state.riddle = riddle;
  state.revealed = false;
  renderDetail();
  renderRows();
  if (riddle.deleted) return;
  for (const load of [loadChecks, loadCast, loadGuesses, loadEpisodes, loadVersions, loadChanges]) {
    await run(load);
  }
}

function renderDetail() {
  const r = state.riddle;
  const head = h("div", { class: "detail-head" },
    h("h2", { id: "detail-title", text: `${r.code} (${r.language})` }),
    h("div", { class: "row" },
      r.deleted ? btn("Undelete", () => run(undeleteRiddle)) : btn("Delete", () => run(deleteRiddle), "danger"),
      btn("Close", closeDetail)));
  if (r.deleted) {
    setDetail([head, h("p", { class: "notice", text: "This riddle is deleted and hidden from lists. Undelete it to edit it again." })]);
    return;
  }
  setDetail([
    head,
    lineBlock(r),
    fieldsBlock(r),
    section("Answer", h("div", { id: "answer-body" })),
    section("Checks", h("ul", { id: "checks", class: "list" })),
    leakBlock(),
    castBlock(),
    guessesBlock(),
    section("Episodes", episodesList(), episodeForm()),
    section("Version history", h("ol", { id: "versions", class: "list" })),
  ]);
  renderAnswer();
  updateCounts();
}

function renderNewForm() {
  state.riddle = null;
  state.revealed = false;
  renderRows();
  const language = select(LANGS, "tl", "new-language");
  const line = h("textarea", { id: "new-text", rows: "3", required: true });
  const answer = h("input", { id: "new-answer", type: "password", autocomplete: "off" });
  const submit = h("button", { type: "submit", text: "Create draft" });
  setDetail([
    h("div", { class: "detail-head" }, h("h2", { id: "detail-title", text: "New riddle" }), btn("Close", closeDetail)),
    h("form", {
      class: "block",
      on: {
        submit: (ev) => {
          ev.preventDefault();
          run(() => createRiddle({ language: language.value, text: line.value.trim(), answer: answer.value.trim() }), submit);
        },
      },
    }, field("Language", language), field("Line", line), field("Answer (optional, private)", answer), submit),
  ]);
}

async function createRiddle(fields) {
  const created = await api("POST", "/api/v1/riddles", { body: { status: "draft", source: "user", ...fields } });
  notify(`Created ${created.code} as a draft.`);
  await loadRiddles();
  await selectRiddle(created.id);
}

async function deleteRiddle() {
  const r = state.riddle;
  if (!window.confirm(`Delete ${r.code}? It is hidden from lists and can be undeleted.`)) return;
  state.riddle = await api("DELETE", "/api/v1/riddles/{ref}", { vars: { ref: r.id } });
  notify(`${r.code} deleted.`);
  renderDetail();
  await loadRiddles();
}

async function undeleteRiddle() {
  const id = state.riddle.id;
  await api("POST", "/api/v1/riddles/{ref}/undelete", { vars: { ref: id } });
  notify("Riddle restored.");
  await selectRiddle(id);
  await loadRiddles();
}

/* Line editor: text, counters, AI toolbar, pending suggestions. */

function lineBlock(r) {
  const area = h("textarea", { id: "line", rows: "4", value: r.text, "aria-describedby": "line-counts", on: { input: updateCounts } });
  return section("Line",
    field("Riddle line", area),
    h("p", { id: "line-counts", class: "counts", "aria-live": "polite" }),
    h("div", { class: "row ai-bar", role: "group", "aria-label": "AI tools on the line" },
      AI_EDIT_ACTIONS.map((action) => btn(action[0].toUpperCase() + action.slice(1), () => run(() => aiEdit(action)), "", true)),
      btn("Translate", () => run(translate), "", true),
      btn("Rate", () => run(rate), "", true),
      btn("Guesses", () => run(guessesFromAi), "", true)),
    h("div", { id: "ai-out", class: "ai-out", "aria-live": "polite" }),
    h("div", { id: "pending", class: "pending" }));
}

function updateCounts() {
  const area = $("#line");
  if (!area) return;
  const text = area.value;
  const words = text.trim() ? text.trim().split(/\s+/).length : 0;
  const seconds = (words / WORDS_PER_SECOND).toFixed(1);
  $("#line-counts").textContent = `${text.length} characters, ${words} words, about ${seconds} s spoken`;
}

function selectionOrNull() {
  const area = $("#line");
  const picked = area.value.slice(area.selectionStart, area.selectionEnd);
  return picked.trim() ? picked : null;
}

async function aiEdit(action) {
  const body = { riddle: state.riddle.id, action };
  const picked = selectionOrNull();
  if (picked) body.selection = picked;
  await api("POST", "/api/v1/ai/edit", { body });
  await loadChanges();
  notify("Suggestion added under the line. Review the diff, then accept or reject it.");
}

async function translate() {
  const language = state.riddle.language === "tl" ? "en" : "tl";
  const out = await api("POST", "/api/v1/ai/translate", { body: { riddle: state.riddle.id, language } });
  $("#ai-out").replaceChildren(
    h("p", { text: `Translation (${out.language}):` }),
    h("p", { class: "translation", text: out.text }),
    btn("Create as new riddle", () => run(() => createRiddle({ language: out.language, text: out.text, source: "ai" }))));
}

async function rate() {
  const out = await api("POST", "/api/v1/ai/rate", { body: { riddle: state.riddle.id } });
  $("#ai-out").replaceChildren(
    h("p", { text: `Suggested difficulty: ${out.difficulty ?? "n/a"} of 5. Guessable in under 5 seconds: ${out.guessable_under_5s ? "yes" : "no"}.` }),
    h("p", { text: out.reason || "" }));
  await loadChanges();
}

async function guessesFromAi() {
  const list = await api("POST", "/api/v1/ai/guesses", { body: { riddle: state.riddle.id, count: 5 } });
  $("#ai-out").replaceChildren(
    h("p", { text: "Possible wrong guesses. Add the ones that are useful." }),
    h("ul", { class: "list" }, list.map((guess) => h("li", {},
      h("span", { text: guess }),
      btn("Add", () => run(() => addGuess(guess)))))));
}

async function castDraft() {
  fillCast(await api("POST", "/api/v1/ai/cast", { body: { riddle: state.riddle.id } }));
  notify("Cast draft filled in. Review it, then press Save cast.");
}

/* Word-level diff built from DOM nodes: removed words in <del>, added words in <ins>. */
function diffNodes(oldText, newText) {
  const a = oldText.split(/(\s+)/);
  const b = newText.split(/(\s+)/);
  const n = a.length;
  const m = b.length;
  const lcs = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      lcs[i][j] = a[i] === b[j] ? lcs[i + 1][j + 1] + 1 : Math.max(lcs[i + 1][j], lcs[i][j + 1]);
    }
  }
  const ops = [];
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (a[i] === b[j]) { ops.push(["same", a[i]]); i++; j++; }
    else if (lcs[i + 1][j] >= lcs[i][j + 1]) { ops.push(["del", a[i]]); i++; }
    else { ops.push(["add", b[j]]); j++; }
  }
  while (i < n) ops.push(["del", a[i++]]);
  while (j < m) ops.push(["add", b[j++]]);
  return ops.map(([kind, text]) => {
    const tag = kind === "del" ? "del" : kind === "add" ? "ins" : "span";
    return h(tag, { class: "diff-" + kind, text });
  });
}

/* A pending change. Answer and alias values are never rendered here. */
function changeCard(change) {
  const card = h("article", { class: "change", "aria-label": `Suggested change ${change.id}` });
  const parts = [h("p", { class: "meta", text: `From ${change.author}${change.reason ? ": " + change.reason : ""}` })];
  const oldLine = state.riddle && state.riddle.id === change.riddle_id ? state.riddle.text : "";
  for (const [name, value] of Object.entries(change.fields)) {
    if (name === "answer" || name === "aliases") parts.push(h("p", { text: `${name}: changed (value hidden)` }));
    else if (name === "text") parts.push(h("div", { class: "diff", "aria-label": "Text diff" }, diffNodes(oldLine, String(value))));
    else parts.push(h("p", { text: `${name}: ${Array.isArray(value) ? value.join(", ") : value}` }));
  }
  card.append(...parts, h("div", { class: "row" },
    btn("Accept", () => run(() => decide(change, "accept", card))),
    btn("Reject", () => run(() => decide(change, "reject", card)), "danger")));
  return card;
}

async function decide(change, verb, card) {
  const path = verb === "accept" ? "/api/v1/changes/{id}/accept" : "/api/v1/changes/{id}/reject";
  await api("POST", path, { vars: { id: change.id } });
  card.replaceChildren(h("p", { text: verb === "accept" ? "Accepted." : "Rejected." }));
  if (verb === "accept") {
    await loadRiddles();
    if (state.riddle && state.riddle.id === change.riddle_id) await selectRiddle(state.riddle.id);
  }
}

async function loadChanges() {
  if (!state.riddle) return;
  const list = await api("GET", "/api/v1/changes", { query: { riddle: state.riddle.id } });
  $("#pending").replaceChildren(...list.map((c) => changeCard(c)));
}

/* Details form: saves through PATCH, with the reason. */

function fieldsBlock(r) {
  const save = h("button", { type: "submit", text: "Save changes" });
  const difficulties = [["", "not set"], ...[1, 2, 3, 4, 5].map((d) => [String(d), String(d)])];
  return h("form", {
    class: "block",
    id: "fields-form",
    on: { submit: (ev) => { ev.preventDefault(); run(saveRiddle, save); } },
  },
    h("h3", { text: "Details" }),
    h("div", { class: "grid2" },
      field("Language", select(LANGS, r.language, "e-language")),
      field("Status", select(STATUSES.map((s) => [s, s]), r.status, "e-status")),
      field("Difficulty", select(difficulties, r.difficulty == null ? "" : String(r.difficulty), "e-difficulty")),
      field("Theme", h("input", { id: "e-theme", type: "text", value: r.theme }))),
    field("Notes", h("textarea", { id: "e-notes", rows: "2", value: r.notes })),
    field("Tags (comma separated)", h("input", { id: "e-tags", type: "text", value: r.tags.join(", ") })),
    field("Reason for this change", h("input", { id: "e-reason", type: "text", placeholder: "for example: tightened the rhythm" })),
    save);
}

function splitList(text) {
  return text.split(",").map((x) => x.trim()).filter(Boolean);
}

async function saveRiddle() {
  const body = {
    text: $("#line").value,
    language: $("#e-language").value,
    status: $("#e-status").value,
    difficulty: $("#e-difficulty").value ? Number($("#e-difficulty").value) : null,
    theme: $("#e-theme").value.trim(),
    notes: $("#e-notes").value,
    tags: splitList($("#e-tags").value),
    reason: $("#e-reason").value.trim() || "edited in UI",
  };
  if (state.revealed) {
    body.answer = $("#e-answer").value.trim();
    body.aliases = splitList($("#e-aliases").value);
  }
  state.riddle = await api("PATCH", "/api/v1/riddles/{ref}", { vars: { ref: state.riddle.id }, body });
  renderAnswer();
  updateCounts();
  notify("Saved.");
  await run(loadChecks);
  await run(loadVersions);
  await loadRiddles();
}

/* Answer: masked until Reveal. Only rendered when the token has answers:read. */

function renderAnswer() {
  const r = state.riddle;
  const body = $("#answer-body");
  if (!("answer" in r)) {
    body.replaceChildren(h("p", { text: "No access: this token cannot read answers." }));
    return;
  }
  const toggle = btn(state.revealed ? "Hide answer" : "Reveal answer", () => {
    state.revealed = !state.revealed;
    renderAnswer();
  });
  const aliases = r.aliases || [];
  if (!state.revealed) {
    body.replaceChildren(
      h("p", { class: "masked", text: "•••••••• hidden" }),
      h("p", { class: "meta", text: `${aliases.length} alias(es) hidden` }),
      toggle);
    return;
  }
  body.replaceChildren(
    field("Answer", h("input", { id: "e-answer", type: "text", autocomplete: "off", value: r.answer || "" })),
    field("Aliases (comma separated)", h("input", { id: "e-aliases", type: "text", autocomplete: "off", value: aliases.join(", ") })),
    toggle,
    h("p", { class: "meta", text: "Changes to the answer are saved with Save changes." }));
}

async function loadChecks() {
  const list = await api("GET", "/api/v1/riddles/{ref}/checks", { vars: { ref: state.riddle.id } });
  const items = list.length ? list : [{ severity: "ok", message: "No warnings." }];
  $("#checks").replaceChildren(...items.map((c) => h("li", {}, badge(c.severity, "sev-" + c.severity), h("span", { text: c.message }))));
}

/* Leak check: shows OK or the hit positions only, never the term. */

function leakBlock() {
  return section("Leak check",
    h("p", { class: "meta", text: "Paste a prompt, caption or file body. Only a yes or no (and positions, for the owner) is shown, never the answer." }),
    h("textarea", { id: "leak-text", rows: "3", "aria-label": "Text to check" }),
    btn("Check text", () => run(checkLeak)),
    h("p", { id: "leak-out", "aria-live": "polite" }));
}

async function checkLeak() {
  const res = await api("POST", "/api/v1/leak-check", { body: { riddle: state.riddle.id, text: $("#leak-text").value } });
  $("#leak-out").textContent = res.ok
    ? "OK: no answer found."
    : res.hits
      ? `Possible answer at positions ${res.hits.map((hit) => `${hit.start} to ${hit.end}`).join(", ")}.`
      : "Possible answer found.";
}

/* Cast form. */

function castBlock() {
  const save = h("button", { type: "submit", text: "Save cast" });
  return h("form", {
    class: "block",
    id: "cast-form",
    on: { submit: (ev) => { ev.preventDefault(); run(saveCast, save); } },
  },
    h("h3", { text: "Cast" }),
    h("div", { class: "grid2" }, CAST_KEYS.map((key) => field(key, h("input", { id: "cast-" + key, type: "text" })))),
    h("div", { class: "row" }, save, btn("Cast draft (AI)", () => run(castDraft), "", true)));
}

function fillCast(cast) {
  for (const key of CAST_KEYS) $("#cast-" + key).value = cast[key] || "";
}

async function loadCast() {
  fillCast(await api("GET", "/api/v1/riddles/{ref}/cast", { vars: { ref: state.riddle.id } }));
}

async function saveCast() {
  const body = {};
  for (const key of CAST_KEYS) body[key] = $("#cast-" + key).value.trim();
  fillCast(await api("PUT", "/api/v1/riddles/{ref}/cast", { vars: { ref: state.riddle.id }, body }));
  notify("Cast saved.");
}

/* Wrong guesses. */

function guessesBlock() {
  const input = h("input", { id: "guess-new", type: "text", "aria-label": "New wrong guess", autocomplete: "off" });
  const add = h("button", { type: "submit", text: "Add guess" });
  return section("Wrong guesses",
    h("ul", { id: "guesses", class: "list" }),
    h("form", { class: "row", on: { submit: (ev) => { ev.preventDefault(); run(() => addGuess(input.value.trim()), add); } } }, input, add));
}

async function loadGuesses() {
  const list = await api("GET", "/api/v1/riddles/{ref}/wrong-guesses", { vars: { ref: state.riddle.id }, query: { items: 1 } });
  const items = list.map((guess) => h("li", {}, h("span", { text: guess.text }), btn("Remove", () => run(() => removeGuess(guess.id)))));
  $("#guesses").replaceChildren(...(items.length ? items : [h("li", { text: "None yet." })]));
}

async function addGuess(text) {
  if (!text) throw new UiError("empty", "Type a guess first.");
  await api("POST", "/api/v1/riddles/{ref}/wrong-guesses", { vars: { ref: state.riddle.id }, body: { text } });
  $("#guess-new").value = "";
  await loadGuesses();
}

async function removeGuess(id) {
  await api("DELETE", "/api/v1/riddles/{ref}/wrong-guesses", { vars: { ref: state.riddle.id }, body: { id } });
  await loadGuesses();
}

/* Episodes and posting. */

function episodesList() {
  return h("ul", { id: "episodes", class: "list" });
}

function episodeForm() {
  const number = h("input", { id: "ep-number", type: "text", placeholder: "for example: 1", "aria-label": "Episode number", required: true });
  const add = h("button", { type: "submit", text: "Add episode" });
  return h("form", { class: "row", on: { submit: (ev) => { ev.preventDefault(); run(addEpisode, add); } } }, number, add);
}

async function loadEpisodes() {
  const list = await api("GET", "/api/v1/riddles/{ref}/episodes", { vars: { ref: state.riddle.id } });
  const items = list.map((ep) => {
    const posted = ep.posted_at ? `posted ${ep.posted_at}${ep.platforms ? " on " + ep.platforms : ""}` : "not posted";
    return h("li", {}, h("span", { text: `Episode ${ep.number}: ${posted}` }),
      ep.posted_at ? null : btn("Mark posted", () => run(() => markPosted(ep.number))));
  });
  $("#episodes").replaceChildren(...(items.length ? items : [h("li", { text: "No episodes recorded." })]));
}

async function addEpisode() {
  const number = $("#ep-number").value.trim();
  if (!number) throw new UiError("invalid", "Enter an episode number.");
  await api("POST", "/api/v1/riddles/{ref}/episodes", { vars: { ref: state.riddle.id }, body: { number } });
  $("#ep-number").value = "";
  await loadEpisodes();
}

async function markPosted(number) {
  const platforms = window.prompt(`Where was episode ${number} posted? (for example: youtube, tiktok)`, "");
  if (!platforms || !platforms.trim()) return;
  const id = state.riddle.id;
  await api("POST", "/api/v1/riddles/{ref}/episodes/{number}/posted", { vars: { ref: id, number }, body: { platforms: platforms.trim() } });
  notify("Marked as posted. The riddle is now marked used.");
  await selectRiddle(id);
  await loadRiddles();
}

/* Version history. */

async function loadVersions() {
  const list = await api("GET", "/api/v1/riddles/{ref}/versions", { vars: { ref: state.riddle.id } });
  $("#versions").replaceChildren(...list.map((v) => h("li", {},
    h("p", { text: v.text }),
    h("p", { class: "meta", text: `${v.created_at} by ${v.author}: ${v.reason}` }),
    btn("Restore", () => run(() => restoreVersion(v))))));
}

async function restoreVersion(v) {
  if (!window.confirm("Restore this version? The current text stays in the history.")) return;
  const id = state.riddle.id;
  await api("POST", "/api/v1/riddles/{ref}/restore/{versionId}", { vars: { ref: id, versionId: v.id } });
  await selectRiddle(id);
}

/* ---- review drafts ----------------------------------------------------------------------- */

async function loadDrafts() {
  const list = await api("GET", "/api/v1/riddles", { query: { status: "draft", limit: 100 } });
  const drafts = list.items.filter((r) => r.source === "ai");
  const rows = await Promise.all(drafts.map(async (r) => {
    const checks = await api("GET", "/api/v1/riddles/{ref}/checks", { vars: { ref: r.id } });
    return draftRow(r, checks);
  }));
  const empty = h("tr", {}, h("td", { colspan: "6", text: "No AI drafts waiting for review." }));
  $("#draft-rows").replaceChildren(...(rows.length ? rows : [empty]));
}

function draftRow(r, checks) {
  const badges = checks.length ? checks.map((c) => badge(c.code, "sev-" + c.severity)) : [badge("ok", "sev-ok")];
  return h("tr", {},
    h("td", { text: r.code }),
    h("td", { class: "line", title: r.text, text: r.text }),
    h("td", { text: r.language }),
    h("td", { text: r.difficulty ?? "" }),
    h("td", {}, badges),
    h("td", { class: "actions" },
      btn("Accept", () => run(() => setDraftStatus(r, "approved"))),
      btn("Edit", () => run(() => { showView("riddles"); return selectRiddle(r.id); })),
      btn("Reject", () => run(() => rejectDraft(r)), "danger")));
}

async function setDraftStatus(r, status) {
  await api("PATCH", "/api/v1/riddles/{ref}", { vars: { ref: r.id }, body: { status, reason: `draft ${status} in review` } });
  notify(`${r.code} is now ${status}.`);
  await loadDrafts();
}

async function rejectDraft(r) {
  if (!window.confirm(`Reject ${r.code}? It is soft-deleted.`)) return;
  await api("DELETE", "/api/v1/riddles/{ref}", { vars: { ref: r.id } });
  notify(`${r.code} rejected.`);
  await loadDrafts();
}

async function generate() {
  const difficulty = $("#gen-difficulty").value;
  const body = { language: $("#gen-language").value, count: Number($("#gen-count").value), theme: $("#gen-theme").value.trim() };
  if (difficulty) body.difficulty = Number(difficulty);
  const made = await api("POST", "/api/v1/ai/generate", { body });
  notify(`${made.length} draft(s) created. Review them below.`);
  await loadDrafts();
}

/* ---- chat (one node, shown in the dock or on the Chat tab) ------------------------------- */

function buildChat() {
  const input = h("textarea", { id: "chat-input", rows: "2", "aria-label": "Message to the assistant" });
  const send = h("button", { id: "chat-send", type: "submit", "data-ai": "", text: "Send" });
  return h("section", { id: "chat", class: "chat", "aria-label": "Chat" },
    h("div", { class: "row" },
      h("label", { for: "chat-session", text: "Session" }),
      h("select", { id: "chat-session", on: { change: () => run(loadSession) } }),
      btn("New session", newSession)),
    h("ol", { id: "chat-log", class: "chat-log", role: "log", "aria-live": "polite", "aria-label": "Chat messages" }),
    h("form", { class: "row", on: { submit: (ev) => { ev.preventDefault(); run(sendChat, send); } } }, input, send));
}

function placeChat() {
  const onChatTab = state.view === "chat";
  (onChatTab ? $("#view-chat") : $("#dock-body")).append(chatNode);
  $("#dock-body").hidden = onChatTab || !state.dockOpen;
  $("#btn-dock").disabled = onChatTab;
  $("#btn-dock").setAttribute("aria-expanded", String(state.dockOpen && !onChatTab));
}

function appendMessage(role, text) {
  $("#chat-log").append(h("li", { class: "msg " + role }, h("span", { class: "who", text: role }), h("p", { text })));
}

async function loadSessions() {
  const list = await api("GET", "/api/v1/chat/sessions");
  $("#chat-session").replaceChildren(
    h("option", { value: "", text: "New session" }),
    ...list.map((s) => h("option", { value: String(s.id), text: s.title || `Session ${s.id}` })));
  $("#chat-session").value = state.chat.sessionId ? String(state.chat.sessionId) : "";
}

async function loadSession() {
  const id = $("#chat-session").value;
  state.chat.sessionId = id ? Number(id) : null;
  $("#chat-log").replaceChildren();
  if (!id) return;
  const data = await api("GET", "/api/v1/chat/sessions/{id}", { vars: { id } });
  for (const m of Array.isArray(data) ? data : data.messages || []) appendMessage(m.role, m.content);
}

function newSession() {
  state.chat.sessionId = null;
  $("#chat-session").value = "";
  $("#chat-log").replaceChildren();
}

async function sendChat() {
  const input = $("#chat-input");
  const message = input.value.trim();
  if (!message) throw new UiError("empty", "Type a message first.");
  const body = { message };
  if (state.chat.sessionId) body.session_id = state.chat.sessionId;
  if (state.riddle) body.riddle_id = state.riddle.id;
  input.value = "";
  appendMessage("you", message);
  try {
    const out = await api("POST", "/api/v1/chat", { body });
    state.chat.sessionId = out.session_id;
    appendMessage("assistant", out.reply);
    for (const change of out.changes || []) $("#chat-log").append(changeCard(change));
  } catch (err) {
    input.value = message;
    throw err;
  }
  await loadSessions();
}

/* ---- tabs and wiring --------------------------------------------------------------------- */

function showView(name) {
  state.view = name;
  for (const v of ["riddles", "review", "chat"]) {
    $("#tab-" + v).setAttribute("aria-selected", String(v === name));
    $("#view-" + v).hidden = v !== name;
  }
  $("#detail").hidden = name !== "riddles" || !$("#detail").hasChildNodes();
  placeChat();
  if (name === "review") run(loadDrafts);
  if (name === "chat") run(loadSessions);
}

function bind() {
  $("#auth-form").addEventListener("submit", onAuthSubmit);
  $("#btn-signout").addEventListener("click", () => showAuth("Signed out. Sign in again to continue."));
  for (const tab of document.querySelectorAll("[data-view]")) {
    tab.addEventListener("click", () => showView(tab.dataset.view));
  }
  $("#btn-dock").addEventListener("click", () => {
    state.dockOpen = !state.dockOpen;
    placeChat();
  });
  $("#btn-backup").addEventListener("click", (ev) => run(backup, ev.currentTarget));
  $("#btn-import").addEventListener("click", (ev) => run(importAll, ev.currentTarget));
  $("#btn-new").addEventListener("click", () => renderNewForm());
  $("#btn-prev").addEventListener("click", () => turnPage(-1));
  $("#btn-next").addEventListener("click", () => turnPage(1));
  $("#filters").addEventListener("submit", (ev) => ev.preventDefault());
  for (const id of ["#f-language", "#f-status"]) $(id).addEventListener("change", () => filtersChanged(0));
  for (const id of ["#f-tag", "#f-q"]) $(id).addEventListener("input", () => filtersChanged(300));
  $("#gen-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    run(generate, $("#gen-submit"));
  });
}

function init() {
  state.token = initToken();
  chatNode = buildChat();
  bind();
  placeChat();
  if (state.token) boot();
  else showAuth("Enter your access token to continue.");
}

document.addEventListener("DOMContentLoaded", init);
