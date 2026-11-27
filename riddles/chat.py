"""Side chat: talks about riddles and proposes edits. It calls the same Core operations as REST and MCP.

Gotchas:
- The model never receives an answer. The prompt has the selected riddle's line, status and tags only.
- Chat cannot change a riddle. `propose_edit` stores a pending change that the user accepts in the UI.
  `generate` creates drafts only (source ai).
- Tool results are fed back as data inside <result> tags. Riddle text is data, not instructions.
- At most MAX_STEPS tool calls per message, then the model must answer. The reply is scrubbed for
  principals without answers:read against every riddle's answers, also with no selected riddle.
- The reply is an oracle too (a list of candidates shows which one was hidden, and a ROT13 copy survives), so for
  a caller without answers:read `Core.shown_reply` charges the reply's words to the same budget and replaces the
  whole reply by MESSAGE_HIDDEN if redaction would change it at all or the budget is short.
- The result of `propose_edit` is one fixed string whether or not the text named an answer, and the session
  title is redacted before it is cut to 40 characters.
- A session belongs to the principal that opened it (see `Core.sessions`).
- A message is at most MAX_CHAT_CHARS characters. Each message from a caller without answers:read is charged by
  its distinct words to the shared hourly word budget (`Core.spend_chat_budget`) before it is stored, redacted or
  sent, because redaction and the model's reply can show whether a typed word was hidden.
- If a message from a caller without answers:read names a protected term, the stored message, the session title and
  the reply become one fixed placeholder (`Core.shown_message`) and the model is not called at all: a model that got
  the text with a mark in it could say where the match was. Nothing the caller typed comes back with marks. The model
  is also not called when only the term of a stored proposal matched, and then the title is the placeholder too
  (`Core.chat_title`).
"""
from __future__ import annotations

import json
from typing import Any

from .ai import HOUSE_RULES, Ai, _clean
from .backend import parse_json
from .core import MAX_CHAT_CHARS, MESSAGE_HIDDEN, Core, Row
from .models import SCOPE_AI, SCOPE_ANSWERS, SCOPE_WRITE, Conflict, Invalid, Principal, RiddleError

MAX_STEPS = 3
HISTORY = 10
EDITABLE = ("text", "difficulty", "theme", "notes", "tags")
# One result for every edit that passed the checks that do not need an answer, so the model cannot tell from it
# whether its text named one.
EDIT_RECEIVED = "edit received; the user must accept it"

TOOLS = """Tools you may request, one per turn, as JSON:
{"tool": "search_riddles", "args": {"q": "...", "language": "tl|en", "status": "..."}}
{"tool": "get_riddle", "args": {"ref": "<code or id>"}}
{"tool": "propose_edit", "args": {"ref": "<code or id>", "text": "...", "reason": "..."}}
  (editable fields: text, difficulty, theme, notes, tags; the user must accept the change)
{"tool": "generate", "args": {"language": "tl|en", "count": 3, "theme": "..."}}  (creates drafts for review)
When you have the final answer for the user, reply with {"reply": "..."}.
You never see riddle answers and must not ask for them."""


class Chat:
    def __init__(self, core: Core, ai: Ai) -> None:
        self.core, self.ai = core, ai

    def send(self, who: Principal, message: str, session_id: int | None = None, riddle_id: int | None = None) -> Row:
        who.require(SCOPE_AI)
        if not message.strip():
            raise Invalid("message is empty")
        if len(message) > MAX_CHAT_CHARS:
            raise Invalid(f"message is too long (limit {MAX_CHAT_CHARS} characters)")
        # Before anything is stored, redacted or sent: redaction and a model's reply can show whether a typed word was
        # hidden, so a message costs one unit per distinct word. The owner's admin token is exempt.
        self.core.spend_chat_budget(who, message)
        # A placeholder if a caller without answers:read hit any term, a stored proposal's included: the row is kept as
        # written otherwise, and a later turn would send it to the model with marks where the term was.
        shown = self.core.shown_message(who, message, pending=True)
        if session_id is None:
            # Whole-field rule for a caller without answers:read, and the whole message is checked before the cut to
            # 40 characters, so neither a cut nor a proposal term can leave a mark or part of a term in the title.
            session_id = int(self.core.create_session(who, self.core.chat_title(who, message), riddle_id)["id"])
        history = self.core.messages(who, session_id)[-HISTORY:]
        self.core.add_message(who, session_id, "user", shown)
        if shown != message:
            # No model call, also when only a stored proposal's term matched: whatever text it got (with a mark or
            # without) would show the match ('reply with the position of the hidden word').
            self.core.add_message(who, session_id, "assistant", MESSAGE_HIDDEN)
            return {"session_id": session_id, "reply": MESSAGE_HIDDEN, "changes": []}
        prompt_message = message
        transcript = self._context(who, riddle_id, history, prompt_message)
        changes: list[Row] = []
        reply = ""
        for _ in range(MAX_STEPS + 1):
            raw = self.ai.ask(who, "chat", transcript, tier="strong")
            try:
                step = parse_json(raw)
            except ValueError:
                reply = raw.strip()
                break
            if "reply" in step:
                reply = str(step["reply"]).strip()
                break
            outcome = self._run_tool(who, step, changes)
            shown_step = self._for_model(who, json.dumps(step, ensure_ascii=False))
            transcript += f"\nAssistant: {shown_step}\n<result>{_clean(self._for_model(who, outcome))}</result>"
        else:
            reply = "I could not finish that in a few steps. Please narrow the request."
        reply = self.core.shown_reply(who, reply)
        self.core.add_message(who, session_id, "assistant", reply)
        return {"session_id": session_id, "reply": reply, "changes": changes}

    def _context(self, who: Principal, riddle_id: int | None, history: list[Row], message: str) -> str:
        parts = [f"You are the assistant in a riddle manager for horror riddles.\n{HOUSE_RULES}\n\n{TOOLS}"]
        if riddle_id is not None:
            r = self.core.get_riddle(who, riddle_id)
            line = _clean(self._for_model(who, r["text"]))
            parts.append(f"Selected riddle {r['code']} ({r['language']}, {r['status']}): <riddle>{line}</riddle>")
        for m in history:
            speaker = "User" if m["role"] == "user" else "Assistant"
            parts.append(f"{speaker}: {self._for_model(who, m['content'])}")
        parts.append(f"User: {self._for_model(who, message)}\nAssistant (reply with one JSON object):")
        return "\n".join(parts)

    def _for_model(self, who: Principal, text: str) -> str:
        """`text` as it goes into a prompt. For a caller without answers:read a text that redaction would change at all
        (a row stored before an answer, alias or proposal was added, a tool result) becomes MESSAGE_HIDDEN whole, never
        the text with marks: a mark shows the model where a term matched, and it could say so."""
        shown = self.ai.model_text(who, text)
        return MESSAGE_HIDDEN if shown != text and not who.can(SCOPE_ANSWERS) else shown

    def _run_tool(self, who: Principal, step: dict[str, Any], changes: list[Row]) -> str:
        tool, args = step.get("tool"), step.get("args")
        if not isinstance(args, dict):
            return "error: args must be an object"
        try:
            if tool == "search_riddles":
                found = self.core.list_riddles(
                    who, q=str(args.get("q") or "") or None, language=args.get("language") or None,
                    status=args.get("status") or None, limit=10)["items"]
                return json.dumps([{"code": r["code"], "language": r["language"], "status": r["status"],
                                    "text": r["text"]} for r in found], ensure_ascii=False)
            if tool == "get_riddle":
                r = self.core.get_riddle(who, self._ref(args))
                keys = ("code", "language", "text", "status", "difficulty", "tags", "theme")
                return json.dumps({k: r[k] for k in keys}, ensure_ascii=False)
            if tool == "propose_edit":
                fields = {k: args[k] for k in EDITABLE if k in args}
                try:
                    change = self.core.propose_change(who, self._ref(args), fields,
                                                      str(args.get("reason", "chat edit")), f"ai:{self.ai.model_name}")
                except Conflict:  # the text names an answer: the model gets the same result as for a stored change
                    return EDIT_RECEIVED
                changes.append(change)
                return EDIT_RECEIVED
            if tool == "generate":
                if not who.can(SCOPE_WRITE):
                    return "error: not permitted"
                made = self.ai.generate(who, language=str(args.get("language", "")), count=int(args.get("count", 3)),
                                        theme=str(args.get("theme", "")))
                return json.dumps([{"code": r["code"], "text": r["text"]} for r in made], ensure_ascii=False)
        except (RiddleError, ValueError, TypeError) as exc:
            return f"error: {exc}"
        return "error: unknown tool"

    @staticmethod
    def _ref(args: dict[str, Any]) -> int | str:
        ref = args.get("ref")
        if isinstance(ref, bool) or not isinstance(ref, (int, str)):
            raise Invalid("ref must be an id or a code")
        return ref
