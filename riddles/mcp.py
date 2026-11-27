"""Model Context Protocol server over stdio. Hand-written JSON-RPC 2.0, standard library only.

Gotchas:
- stdout carries protocol replies only: one JSON object per line. Diagnostics go to stderr and never hold riddle data.
- Tools the principal may not use are not listed. Calling one, or an unknown name, returns isError 'not permitted'.
- The answer is returned only by get_answer (needs answers:read). Every other tool goes through Core, which redacts.
- A failed tool call is an isError result with the message only. Tracebacks never reach the client.
- Arguments are checked against each tool's JSON Schema here, before Core is called.
- Over HTTP (`handle_http`, used by POST /mcp in api.py) the same dispatch runs: one message in, one JSON reply out,
  no batches, no SSE. Tools are hidden by the token's scopes on both transports.
"""
from __future__ import annotations

import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, TextIO

from .core import Row
from .models import (
    CAST_FIELDS,
    LANGUAGES,
    SCOPE_AI,
    SCOPE_ANSWERS,
    SCOPE_EPISODES,
    SCOPE_READ,
    SCOPE_WRITE,
    STATUSES,
    Principal,
    RiddleError,
)

PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
LATEST_VERSION = "2025-06-18"
SERVER_INFO: dict[str, str] = {"name": "riddle-manager", "version": "0.1.0"}

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

ANSWER_NOTE = "The answer is private: it is never returned except by get_answer."
AI_NOT_CONFIGURED = "AI is not configured"
NOT_PERMITTED = "not permitted"

Schema = dict[str, Any]


class CoreLike(Protocol):
    """The part of riddles.core.Core that the MCP tools use. Core and riddles.remote.RemoteCore both satisfy it."""

    def list_riddles(self, who: Principal, *, language: str | None = None, status: str | None = None,
                     tag: str | None = None, q: str | None = None, limit: int = 100, offset: int = 0) -> Row: ...

    def get_riddle(self, who: Principal, ref: int | str) -> Row: ...

    def next_riddle(self, who: Principal, language: str | None = None, status: str = "approved") -> Row | None: ...

    def get_cast(self, who: Principal, ref: int | str) -> Row: ...

    def set_cast(self, who: Principal, ref: int | str, cast: Mapping[str, str]) -> Row: ...

    def prompt_export(self, who: Principal, ref: int | str) -> Row: ...

    def find_duplicates(self, who: Principal, text: str) -> list[Row]: ...

    def check_text(self, who: Principal, ref: int | str, text: str) -> Row: ...

    def episodes(self, who: Principal, ref: int | str | None = None) -> list[Row]: ...

    def record_episode(self, who: Principal, ref: int | str, number: str, **fields: Any) -> Row: ...

    def mark_posted(self, who: Principal, ref: int | str, number: str, platforms: str,
                    posted_at: str | None = None) -> Row: ...

    def create_riddle(self, who: Principal, *, language: str, text: str, code: str = "", answer: str = "",
                      aliases: Sequence[str] = (), tags: Sequence[str] = (), difficulty: int | None = None,
                      theme: str = "", status: str = "draft") -> Row: ...

    def update_riddle(self, who: Principal, ref: int | str, changes: Mapping[str, Any],
                      reason: str = "edited") -> Row: ...

    def set_status(self, who: Principal, ref: int | str, status: str) -> Row: ...


class AiLike(Protocol):
    """The part of riddles.ai.Ai that the MCP tools use. Ai satisfies it; tests pass stubs."""

    def edit(self, who: Principal, ref: int | str, action: str, selection: str | None = None) -> Row: ...

    def generate(self, who: Principal, *, language: str, count: int = 5, theme: str = "",
                 difficulty: int | None = None) -> list[Row]: ...


class ProtocolError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ArgError(ValueError):
    """A tool argument does not match its schema."""


# ---- schema helpers -------------------------------------------------------------------------

def _prop(kind: str | list[str], description: str, **extra: Any) -> Schema:
    return {"type": kind, "description": description, **extra}


def _obj(props: Mapping[str, Schema], required: tuple[str, ...] = ()) -> Schema:
    return {"type": "object", "properties": dict(props), "required": list(required), "additionalProperties": False}


def _strings(description: str) -> Schema:
    return {"type": "array", "items": {"type": "string"}, "description": description}


REF = _prop(["integer", "string"], "Riddle id (integer) or code such as E01 (string).", minimum=1, minLength=1)
LANGUAGE = _prop("string", "Language code.", enum=list(LANGUAGES))
STATUS = _prop("string", "Riddle status.", enum=list(STATUSES))
TEXT = _prop("string", "Riddle line or text to check.")
DIFFICULTY = _prop("integer", "Difficulty from 1 (easy) to 5 (hard).", minimum=1, maximum=5)
NUMBER = _prop("string", "Episode number, as text, for example '1'.")
PLATFORMS = _prop("string", "Where the episode was posted, for example 'tiktok,youtube'.")
CAST = _obj({f: _prop("string", f"Cast field '{f}'.") for f in CAST_FIELDS})
CHANGES = _obj({
    "language": LANGUAGE,
    "text": TEXT,
    "answer": _prop("string", "The answer. Private."),
    "difficulty": _prop(["integer", "null"], "Difficulty 1 to 5, or null to clear.", minimum=1, maximum=5),
    "theme": _prop("string", "Theme text."),
    "status": STATUS,
    "notes": _prop("string", "Free notes."),
    "aliases": _strings("Accepted alternative answers. Private."),
    "tags": _strings("Tags."),
})
EPISODE_FIELDS = _obj({
    "project_slug": _prop("string", "Project folder slug."),
    "language": _prop("string", "Episode language."),
    "folder_path": _prop("string", "Local folder of the episode."),
    "flow_account": _prop("string", "Flow account used."),
    "credits_spent": _prop("number", "Credits spent on renders."),
    "final_path": _prop("string", "Path of the final video."),
    "posted_at": _prop("string", "ISO-8601 time the episode was posted."),
    "platforms": PLATFORMS,
})
ACTION = _prop("string", "What to change.", enum=["tighten", "simpler", "scarier", "poetic"])
COUNT = _prop("integer", "How many riddles to draft.", minimum=1, maximum=20)
THEME = _prop("string", "Optional theme.")


def _kinds_ok(kind: str, value: Any) -> bool:
    if kind == "string":
        return isinstance(value, str)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "array":
        return isinstance(value, list)
    if kind == "object":
        return isinstance(value, dict)
    if kind == "null":
        return value is None
    return False


def _check(value: Any, schema: Mapping[str, Any], where: str) -> None:
    """Check `value` against the small JSON Schema subset used by the tools. Raises ArgError."""
    raw = schema.get("type")
    kinds = [str(k) for k in raw] if isinstance(raw, list) else [str(raw)]
    if not any(_kinds_ok(k, value) for k in kinds):
        raise ArgError(f"{where} must be {' or '.join(kinds)}")
    if "enum" in schema and value not in schema["enum"]:
        raise ArgError(f"{where} must be one of: {', '.join(str(v) for v in schema['enum'])}")
    if isinstance(value, str) and len(value) < int(schema.get("minLength", 0)):
        raise ArgError(f"{where} must not be empty")
    if isinstance(value, int | float) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise ArgError(f"{where} must be at least {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ArgError(f"{where} must be at most {schema['maximum']}")
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            _check(item, schema["items"], f"{where}[{index}]")
    if isinstance(value, dict):
        props: Mapping[str, Any] = schema.get("properties", {})
        extra = sorted(str(k) for k in value if k not in props)
        if schema.get("additionalProperties") is False and extra:
            raise ArgError(f"{where} has unknown field(s): {', '.join(extra)}")
        for key in schema.get("required", []):
            if key not in value:
                raise ArgError(f"{where}.{key} is required")
        for key, item in value.items():
            if key in props:
                _check(item, props[key], f"{where}.{key}")


# ---- tool handlers --------------------------------------------------------------------------

def _list_riddles(s: McpServer, a: dict[str, Any]) -> Any:
    return s.core.list_riddles(s.principal, language=a.get("language"), status=a.get("status"), tag=a.get("tag"),
                               q=a.get("q"), limit=a.get("limit", 100), offset=a.get("offset", 0))


def _get_riddle(s: McpServer, a: dict[str, Any]) -> Any:
    return s.core.get_riddle(s.principal, a["ref"])


def _next_riddle(s: McpServer, a: dict[str, Any]) -> Any:
    return {"riddle": s.core.next_riddle(s.principal, a.get("language"), a.get("status", "approved"))}


def _get_cast(s: McpServer, a: dict[str, Any]) -> Any:
    return s.core.get_cast(s.principal, a["ref"])


def _get_prompt_safe_riddle(s: McpServer, a: dict[str, Any]) -> Any:
    return s.core.prompt_export(s.principal, a["ref"])


def _find_duplicates(s: McpServer, a: dict[str, Any]) -> Any:
    return s.core.find_duplicates(s.principal, a["text"])


def _check_text_for_leaks(s: McpServer, a: dict[str, Any]) -> Any:
    return s.core.check_text(s.principal, a["ref"], a["text"])


def _list_episodes(s: McpServer, a: dict[str, Any]) -> Any:
    return s.core.episodes(s.principal, a.get("ref"))


def _create_riddle(s: McpServer, a: dict[str, Any]) -> Any:
    return s.core.create_riddle(s.principal, language=a["language"], text=a["text"], code=a.get("code", ""),
                                answer=a.get("answer", ""), aliases=a.get("aliases", []), tags=a.get("tags", []),
                                difficulty=a.get("difficulty"), theme=a.get("theme", ""),
                                status=a.get("status", "draft"))


def _update_riddle(s: McpServer, a: dict[str, Any]) -> Any:
    return s.core.update_riddle(s.principal, a["ref"], a["changes"], reason=a.get("reason", "edited"))


def _set_status(s: McpServer, a: dict[str, Any]) -> Any:
    return s.core.set_status(s.principal, a["ref"], a["status"])


def _set_cast(s: McpServer, a: dict[str, Any]) -> Any:
    return s.core.set_cast(s.principal, a["ref"], a["cast"])


def _record_episode(s: McpServer, a: dict[str, Any]) -> Any:
    return s.core.record_episode(s.principal, a["ref"], a["number"], **a.get("fields", {}))


def _mark_posted(s: McpServer, a: dict[str, Any]) -> Any:
    return s.core.mark_posted(s.principal, a["ref"], a["number"], a["platforms"])


def _suggest_edit(s: McpServer, a: dict[str, Any]) -> Any:
    return s.ai_or_raise().edit(s.principal, a["ref"], a["action"], a.get("selection"))


def _generate_riddles(s: McpServer, a: dict[str, Any]) -> Any:
    return s.ai_or_raise().generate(s.principal, language=a["language"], count=a.get("count", 5),
                                    theme=a.get("theme", ""), difficulty=a.get("difficulty"))


def _get_answer(s: McpServer, a: dict[str, Any]) -> Any:
    row = s.core.get_riddle(s.principal, a["ref"])
    return {"answer": row.get("answer", ""), "aliases": row.get("aliases", [])}


# ---- tool table -----------------------------------------------------------------------------

@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    scopes: tuple[str, ...]
    schema: Schema
    handler: Callable[[McpServer, dict[str, Any]], Any]
    needs_ai: bool = False


def _described(text: str) -> str:
    return f"{text} {ANSWER_NOTE}"


TOOLS: tuple[Tool, ...] = (
    Tool("list_riddles", _described("List riddles, with optional language, status, tag and text filters. Paged."),
         (SCOPE_READ,), _obj({
             "language": LANGUAGE, "status": STATUS, "tag": _prop("string", "Tag to match."),
             "q": _prop("string", "Text to search in the line, code, theme and tags."),
             "limit": _prop("integer", "Page size, 1 to 500.", minimum=1, maximum=500),
             "offset": _prop("integer", "Page offset.", minimum=0),
         }), _list_riddles),
    Tool("get_riddle", _described("Get one riddle by id or code: line, status, tags and theme."),
         (SCOPE_READ,), _obj({"ref": REF}, ("ref",)), _get_riddle),
    Tool("next_riddle", _described("Get the next riddle with this status (default approved) whose line does not "
                                   "name its own answer. Returns {riddle: null} when none is left."),
         (SCOPE_READ,), _obj({"language": LANGUAGE, "status": STATUS}), _next_riddle),
    Tool("get_cast", _described("Get the cast and production notes for a riddle."),
         (SCOPE_READ,), _obj({"ref": REF}, ("ref",)), _get_cast),
    Tool("get_prompt_safe_riddle", _described("Get the riddle as a prompt-safe export: line and cast, with answer "
                                              "terms removed."),
         (SCOPE_READ,), _obj({"ref": REF}, ("ref",)), _get_prompt_safe_riddle),
    Tool("find_duplicates", _described("Find riddles whose line is nearly the same as the given text. Returns ids, "
                                       "codes and similarity."),
         (SCOPE_READ,), _obj({"text": TEXT}, ("text",)), _find_duplicates),
    Tool("check_text_for_leaks", _described("Check a caption, prompt or file text for the answer. Returns ok and "
                                            "a short message only, never the matched term, a count or a position."),
         (SCOPE_READ,), _obj({"ref": REF, "text": TEXT}, ("ref", "text")), _check_text_for_leaks),
    Tool("list_episodes", _described("List episodes, for one riddle or for all riddles."),
         (SCOPE_READ,), _obj({"ref": REF}), _list_episodes),
    Tool("create_riddle", _described("Create a riddle. Give the answer only if it should be stored; it is kept "
                                     "private."),
         (SCOPE_WRITE,), _obj({
             "language": LANGUAGE, "text": TEXT, "code": _prop("string", "Optional code, for example E09."),
             "answer": _prop("string", "The answer. Private."),
             "aliases": _strings("Accepted alternative answers. Private."), "tags": _strings("Tags."),
             "difficulty": DIFFICULTY, "theme": THEME, "status": STATUS,
         }, ("language", "text")), _create_riddle),
    Tool("update_riddle", _described("Change fields of a riddle. Every text change is saved as a version."),
         (SCOPE_WRITE,), _obj({"ref": REF, "changes": CHANGES, "reason": _prop("string", "Why it changed.")},
                              ("ref", "changes")), _update_riddle),
    Tool("set_status", _described("Set the status of a riddle."),
         (SCOPE_WRITE,), _obj({"ref": REF, "status": STATUS}, ("ref", "status")), _set_status),
    Tool("set_cast", _described("Set cast fields for a riddle. Only the listed fields are accepted."),
         (SCOPE_WRITE,), _obj({"ref": REF, "cast": CAST}, ("ref", "cast")), _set_cast),
    Tool("record_episode", _described("Record or update an episode row for a riddle. Does not post anything."),
         (SCOPE_EPISODES,), _obj({"ref": REF, "number": NUMBER, "fields": EPISODE_FIELDS}, ("ref", "number")),
         _record_episode),
    Tool("mark_posted", _described("Record that an episode was posted to the given platforms and mark the riddle "
                                   "used. Does not post anything."),
         (SCOPE_EPISODES,), _obj({"ref": REF, "number": NUMBER, "platforms": PLATFORMS},
                                 ("ref", "number", "platforms")), _mark_posted),
    Tool("suggest_edit", _described("Ask the AI for a proposed edit to a riddle. It is saved as a pending change, "
                                    "never applied."),
         (SCOPE_AI,), _obj({"ref": REF, "action": ACTION, "selection": _prop("string", "Part of the line to change.")},
                           ("ref", "action")), _suggest_edit, needs_ai=True),
    Tool("generate_riddles", _described("Ask the AI to draft new riddles as drafts (source ai)."),
         (SCOPE_AI, SCOPE_WRITE), _obj({"language": LANGUAGE, "count": COUNT, "theme": THEME,
                                        "difficulty": DIFFICULTY}, ("language", "count")),
         _generate_riddles, needs_ai=True),
    Tool("get_answer", "Get the private answer and aliases of a riddle. This is the only tool that returns them. "
                       "Needs answers:read.",
         (SCOPE_ANSWERS, SCOPE_READ), _obj({"ref": REF}, ("ref",)), _get_answer),
)

TOOLS_BY_NAME: dict[str, Tool] = {tool.name: tool for tool in TOOLS}


# ---- server ---------------------------------------------------------------------------------

def _tool_ok(value: Any) -> dict[str, Any]:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _error_reply(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _diag(message: str) -> None:
    sys.stderr.write(f"riddle-manager: {message}\n")


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, KeyError):
        return "missing or unknown argument"
    text = str(exc)
    return text if text else "invalid argument"


class McpServer:
    def __init__(self, core: CoreLike, principal: Principal, ai: AiLike | None = None) -> None:
        self.core = core
        self.principal = principal
        self.ai = ai

    def ai_or_raise(self) -> AiLike:
        if self.ai is None:
            raise RiddleError(AI_NOT_CONFIGURED)
        return self.ai

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """One JSON-RPC message in, the reply out. Notifications (no id) get no reply."""
        method = message.get("method")
        has_id = "id" in message
        msg_id = message.get("id")
        if not isinstance(method, str):
            return _error_reply(msg_id, INVALID_REQUEST, "invalid request") if has_id else None
        if not has_id:
            return None
        try:
            result = self._dispatch(method, message.get("params"))
        except ProtocolError as exc:
            return _error_reply(msg_id, exc.code, exc.message)
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def process_line(self, line: str) -> dict[str, Any] | None:
        try:
            message = json.loads(line)
        except ValueError:
            return _error_reply(None, PARSE_ERROR, "parse error")
        if not isinstance(message, dict):
            return _error_reply(None, INVALID_REQUEST, "invalid request")
        return self.process_message(message)

    def process_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        try:
            return self.handle(message)
        except Exception as exc:  # one bad message must not stop the loop
            _diag(f"request failed ({type(exc).__name__})")
            return None if "id" not in message else _error_reply(message["id"], INTERNAL_ERROR, "internal error")

    def visible_tools(self) -> list[Tool]:
        return [tool for tool in TOOLS if self._may(tool)]

    def _may(self, tool: Tool) -> bool:
        return all(self.principal.can(scope) for scope in tool.scopes)

    def _dispatch(self, method: str, params: Any) -> dict[str, Any]:
        if method == "initialize":
            return self._initialize(params)
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [{"name": t.name, "description": t.description, "inputSchema": t.schema}
                              for t in self.visible_tools()]}
        if method == "tools/call":
            return self._call(params)
        raise ProtocolError(METHOD_NOT_FOUND, f"method not found: {method}")

    def _initialize(self, params: Any) -> dict[str, Any]:
        if params is not None and not isinstance(params, dict):
            raise ProtocolError(INVALID_PARAMS, "params must be an object")
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        version = requested if isinstance(requested, str) and requested in PROTOCOL_VERSIONS else LATEST_VERSION
        return {"protocolVersion": version, "capabilities": {"tools": {}}, "serverInfo": dict(SERVER_INFO)}

    def _call(self, params: Any) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ProtocolError(INVALID_PARAMS, "params must be an object")
        name = params.get("name")
        if not isinstance(name, str):
            raise ProtocolError(INVALID_PARAMS, "tool name is required")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            raise ProtocolError(INVALID_PARAMS, "arguments must be an object")
        return self.call_tool(name, arguments)

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        tool = TOOLS_BY_NAME.get(name)
        if tool is None or not self._may(tool):
            return _tool_error(f"tool '{name}' is {NOT_PERMITTED}")
        if tool.needs_ai and self.ai is None:
            return _tool_error(AI_NOT_CONFIGURED)
        try:
            _check(arguments, tool.schema, "arguments")
            value = tool.handler(self, arguments)
        except (RiddleError, ValueError, KeyError) as exc:
            return _tool_error(_error_text(exc))
        except Exception as exc:  # never a traceback on the wire
            _diag(f"tool {name} failed ({type(exc).__name__})")
            return _tool_error("internal error")
        return _tool_ok(value)


def run(core: CoreLike, principal: Principal, ai: AiLike | None = None, stdin: TextIO = sys.stdin,
        stdout: TextIO = sys.stdout) -> None:
    """Serve newline-delimited JSON-RPC until stdin ends. Only protocol replies are written to stdout."""
    server = McpServer(core, principal, ai)
    for raw in stdin:
        line = raw.strip()
        if not line:
            continue
        reply = server.process_line(line)
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False, default=str) + "\n")
            stdout.flush()


def handle_http(body: bytes, who: Principal, core: CoreLike, ai: AiLike | None = None) -> tuple[int, bytes]:
    """One JSON-RPC message from an HTTP POST in, (status, JSON bytes) out. Same dispatch as stdio.

    A notification gets 202 and an empty body. A batch or a body that is not one JSON object gets 400.
    Tools are hidden by `who`'s scopes exactly as on stdio.
    """
    try:
        message = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return 400, _json_bytes(_error_reply(None, PARSE_ERROR, "parse error"))
    if isinstance(message, list):
        return 400, _json_bytes(_error_reply(None, INVALID_REQUEST, "batches are not supported"))
    if not isinstance(message, dict):
        return 400, _json_bytes(_error_reply(None, INVALID_REQUEST, "invalid request"))
    reply = McpServer(core, who, ai).process_message(message)
    if reply is None:
        return 202, b""
    return 200, _json_bytes(reply)


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
