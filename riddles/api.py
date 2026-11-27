"""REST API and static UI for the Riddle Manager.

Every route calls Core (or an allowed module) with the caller's Principal.

Gotchas:
- Bearer tokens are checked by TokenStore.verify. The Principal goes to every Core call, so core.py enforces scopes.
- The Host header must be localhost, 127.0.0.1 or [::1] (any port). That stops DNS rebinding.
  No CORS headers are ever sent.
- Error bodies carry only a code and a message. Tracebacks and riddle data are never logged or returned.
- The UI is read from riddles/ui/ through a name allow-list. Missing files are 404.
- Query and path ints are validated here (422). Core still checks everything else.
- POST /mcp is MCP over HTTP. This module never imports mcp: the server gets a `mcp_handler` hook from cli.py.
  Without the hook /mcp is 404. The Origin header must be same-origin or loopback, or the request is 403.
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlsplit

from . import db
from .core import Core, Ref
from .models import (
    CAST_FIELDS,
    LANGUAGES,
    SCOPE_EPISODES,
    SCOPE_WRITE,
    STATUSES,
    Invalid,
    Principal,
    RiddleError,
)
from .tokens import TokenStore

if TYPE_CHECKING:
    from .ai import Ai
    from .chat import Chat

API = "/api/v1"
MCP_PATH = "/mcp"
MAX_BODY = 1024 * 1024
JSON_TYPE = "application/json; charset=utf-8"
MARKDOWN_TYPE = "text/markdown; charset=utf-8"
UI_DIR = Path(__file__).resolve().parent / "ui"
UI_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.(html|js|css|svg)")
UI_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
}
HTML_CSP = "default-src 'self'; connect-src 'self'; frame-ancestors 'none'"
ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})
LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})
DEFAULT_VIDEOS = Path.home() / "riddle-videos"
DEFAULT_CAST = Path.home() / "foreAcn" / "lab" / "t3-flow-video-assistant" / "formats" / "horror-riddle"
CREATE_FIELDS = frozenset({"language", "text", "code", "answer", "aliases", "tags", "difficulty", "theme",
                           "status", "source", "notes", "reason"})
STRING_FIELDS = frozenset({"language", "text", "code", "answer", "theme", "status", "source", "notes", "reason"})
LIST_FIELDS = frozenset({"aliases", "tags"})

_LOG = logging.getLogger("riddles.api")

# (JSON-RPC body, caller) -> (HTTP status, reply bytes). Provided by cli.py, which may import mcp.
McpHandler = Callable[[bytes, Principal], tuple[int, bytes]]


class ApiError(Exception):
    """An error raised by the API layer itself (auth, host, body, route, AI not configured)."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Reply:
    status: int
    body: bytes
    content_type: str = JSON_TYPE
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class App:
    core: Core
    tokens: TokenStore
    ai: Ai | None
    chat: Chat | None
    videos_dir: Path
    cast_dir: Path
    mcp_handler: McpHandler | None = None


@dataclass(frozen=True)
class Call:
    app: App
    principal: Principal | None
    params: Mapping[str, str]
    query: Mapping[str, list[str]]
    raw: bytes
    headers: Mapping[str, str]  # lower-case names

    @property
    def who(self) -> Principal:
        if self.principal is None:
            raise ApiError(401, "unauthorized", "missing or invalid token")
        return self.principal

    def body(self) -> dict[str, Any]:
        """The JSON body as an object. Empty body is {}."""
        if not self.raw:
            return {}
        try:
            value = json.loads(self.raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise ApiError(400, "bad_json", "body is not valid JSON") from exc
        if not isinstance(value, dict):
            raise ApiError(422, "invalid", "body must be a JSON object")
        return value

    def ref(self, name: str) -> Ref:
        return _ref(self.params[name])

    def path_int(self, name: str) -> int:
        text = self.params[name]
        if not re.fullmatch(r"[0-9]{1,12}", text):
            raise Invalid(f"{name} must be a whole number")
        return int(text)

    def query_str(self, name: str) -> str | None:
        values = self.query.get(name)
        return values[0] if values and values[0] else None

    def query_int(self, name: str, default: int, low: int, high: int) -> int:
        text = self.query_str(name)
        if text is None:
            return default
        if not re.fullmatch(r"-?[0-9]{1,12}", text):
            raise Invalid(f"{name} must be a whole number")
        value = int(text)
        if not low <= value <= high:
            raise Invalid(f"{name} must be {low} to {high}")
        return value

    def query_bool(self, name: str) -> bool:
        text = self.query_str(name)
        if text is None or text == "0" or text == "false":
            return False
        if text == "1" or text == "true":
            return True
        raise Invalid(f"{name} must be true or false")


Handler = Callable[[Call], Reply]


@dataclass(frozen=True)
class Route:
    method: str
    template: str
    handler: Handler
    pattern: re.Pattern[str]
    auth: bool
    body: bool


# ---- replies and errors -----------------------------------------------------------------------

def _json_reply(status: int, payload: Any) -> Reply:
    return Reply(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _error_reply(status: int, code: str, message: str) -> Reply:
    return _json_reply(status, {"error": {"code": code, "message": message}})


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


# ---- field helpers ----------------------------------------------------------------------------

def _ref(text: str) -> Ref:
    """Digits are a riddle id, anything else is a code."""
    if re.fullmatch(r"[0-9]{1,18}", text):
        return int(text)
    return text


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _check_types(body: Mapping[str, Any], nullable: frozenset[str]) -> None:
    """Reject wrong JSON types before Core sees them. Unknown keys are left for Core to refuse."""
    for key, value in body.items():
        if value is None and key in nullable:
            continue
        if key in STRING_FIELDS and not isinstance(value, str):
            raise Invalid(f"{key} must be a string")
        if key in LIST_FIELDS and not _is_str_list(value):
            raise Invalid(f"{key} must be a list of strings")
        if key == "difficulty" and not _is_int(value):
            raise Invalid("difficulty must be an integer")


def _str_req(body: Mapping[str, Any], key: str) -> str:
    value = body.get(key)
    if value is None:
        raise Invalid(f"{key} is required")
    if not isinstance(value, str):
        raise Invalid(f"{key} must be a string")
    return value


def _str_or(body: Mapping[str, Any], key: str, default: str) -> str:
    value = body.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise Invalid(f"{key} must be a string")
    return value


def _str_opt(body: Mapping[str, Any], key: str) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise Invalid(f"{key} must be a string")
    return value


def _int_opt(body: Mapping[str, Any], key: str) -> int | None:
    value = body.get(key)
    if value is None:
        return None
    if not _is_int(value):
        raise Invalid(f"{key} must be an integer")
    return int(value)


def _int_or(body: Mapping[str, Any], key: str, default: int) -> int:
    value = _int_opt(body, key)
    return default if value is None else value


def _list_or(body: Mapping[str, Any], key: str) -> list[str]:
    value = body.get(key)
    if value is None:
        return []
    if not _is_str_list(value):
        raise Invalid(f"{key} must be a list of strings")
    return list(value)


def _ref_req(body: Mapping[str, Any], key: str) -> Ref:
    value = body.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, str)) or value == "":
        raise Invalid(f"{key} must be a riddle id or code")
    if isinstance(value, int):
        return value
    return _ref(value)


def _only(body: Mapping[str, Any], allowed: frozenset[str]) -> None:
    unknown = set(body) - allowed
    if unknown:
        raise Invalid(f"unknown field(s): {', '.join(sorted(unknown))}")


def _one_of(value: str | None, allowed: tuple[str, ...], name: str) -> str | None:
    if value is not None and value not in allowed:
        raise Invalid(f"{name} must be one of {', '.join(allowed)}")
    return value


def _ready(call: Call) -> tuple[Ai, Chat]:
    """AI routes need both the AI and the chat service. Without them: 503."""
    ai, chat = call.app.ai, call.app.chat
    if ai is None or chat is None:
        raise ApiError(503, "ai_not_configured", "AI is not configured")
    return ai, chat


def _backup_folder() -> Path:
    return db.home() / "backups"


# ---- handlers: service ------------------------------------------------------------------------

def h_health(call: Call) -> Reply:
    return _json_reply(200, {"ok": True})


def h_me(call: Call) -> Reply:
    who = call.who
    return _json_reply(200, {"name": who.name, "scopes": sorted(who.scopes)})


def h_stats(call: Call) -> Reply:
    return _json_reply(200, call.app.core.stats(call.who))


# ---- handlers: riddles ------------------------------------------------------------------------

def h_list(call: Call) -> Reply:
    language = _one_of(call.query_str("language"), LANGUAGES, "language")
    status = _one_of(call.query_str("status"), STATUSES, "status")
    tag = call.query_str("tag")
    q = call.query_str("q")
    if q is not None and len(q) > 200:
        raise Invalid("q is too long")
    result = call.app.core.list_riddles(
        call.who, language=language, status=status, tag=tag, q=q,
        include_deleted=call.query_bool("include_deleted"),
        limit=call.query_int("limit", 100, 1, 500), offset=call.query_int("offset", 0, 0, 1_000_000))
    return _json_reply(200, result)


def h_create(call: Call) -> Reply:
    who = call.who
    who.require(SCOPE_WRITE)
    body = call.body()
    _only(body, CREATE_FIELDS)
    _check_types(body, frozenset({"difficulty"}))
    created = call.app.core.create_riddle(
        who, language=_str_req(body, "language"), text=_str_req(body, "text"),
        code=_str_or(body, "code", ""), answer=_str_or(body, "answer", ""),
        aliases=_list_or(body, "aliases"), tags=_list_or(body, "tags"), difficulty=_int_opt(body, "difficulty"),
        theme=_str_or(body, "theme", ""), status=_str_or(body, "status", "draft"),
        source=_str_or(body, "source", "user"), notes=_str_or(body, "notes", ""),
        reason=_str_or(body, "reason", "created"))
    return _json_reply(201, created)


def h_next(call: Call) -> Reply:
    language = _one_of(call.query_str("language"), LANGUAGES, "language")
    status = _one_of(call.query_str("status"), STATUSES, "status") or "approved"
    found = call.app.core.next_riddle(call.who, language, status)
    if found is None:
        return _error_reply(404, "not_found", "no riddle matches")
    return _json_reply(200, found)


def h_duplicates(call: Call) -> Reply:
    text = _str_req(call.body(), "text")
    return _json_reply(200, call.app.core.find_duplicates(call.who, text))


def h_get(call: Call) -> Reply:
    return _json_reply(200, call.app.core.get_riddle(call.who, call.ref("ref"),
                                                     include_deleted=call.query_bool("include_deleted")))


def h_patch(call: Call) -> Reply:
    who = call.who
    who.require(SCOPE_WRITE)
    body = call.body()
    _check_types(body, frozenset({"difficulty"}))
    reason = _str_or(body, "reason", "edited")
    changes = {k: v for k, v in body.items() if k != "reason"}
    return _json_reply(200, call.app.core.update_riddle(who, call.ref("ref"), changes, reason=reason))


def h_delete(call: Call) -> Reply:
    return _json_reply(200, call.app.core.delete_riddle(call.who, call.ref("ref")))


def h_undelete(call: Call) -> Reply:
    return _json_reply(200, call.app.core.undelete_riddle(call.who, call.ref("ref")))


def h_versions(call: Call) -> Reply:
    return _json_reply(200, call.app.core.versions(call.who, call.ref("ref")))


def h_restore(call: Call) -> Reply:
    return _json_reply(200, call.app.core.restore_version(call.who, call.ref("ref"), call.path_int("version_id")))


def h_checks(call: Call) -> Reply:
    return _json_reply(200, call.app.core.checks(call.who, call.ref("ref")))


def h_get_cast(call: Call) -> Reply:
    return _json_reply(200, call.app.core.get_cast(call.who, call.ref("ref")))


def h_put_cast(call: Call) -> Reply:
    who = call.who
    who.require(SCOPE_WRITE)
    body = call.body()
    unknown = set(body) - set(CAST_FIELDS)
    if unknown:
        raise Invalid(f"unknown cast field(s): {', '.join(sorted(unknown))}")
    if not all(isinstance(v, str) for v in body.values()):
        raise Invalid("cast values must be strings")
    return _json_reply(200, call.app.core.set_cast(who, call.ref("ref"), body))


def h_export(call: Call) -> Reply:
    return _json_reply(200, call.app.core.prompt_export(call.who, call.ref("ref")))


def h_episodes(call: Call) -> Reply:
    return _json_reply(200, call.app.core.episodes(call.who, call.ref("ref")))


def h_record_episode(call: Call) -> Reply:
    who = call.who
    who.require(SCOPE_EPISODES)
    body = call.body()
    number = body.get("number")
    if isinstance(number, bool) or not isinstance(number, (int, str)):
        raise Invalid("number is required")
    fields = {k: v for k, v in body.items() if k != "number"}
    if {"who", "ref"} & set(fields):
        raise Invalid("unknown episode field")
    for key, value in fields.items():
        if value is not None and not isinstance(value, (str, int, float)):
            raise Invalid(f"{key} must be a string or number")
    return _json_reply(200, call.app.core.record_episode(who, call.ref("ref"), str(number), **fields))


def h_posted(call: Call) -> Reply:
    who = call.who
    who.require(SCOPE_EPISODES)
    body = call.body()
    platforms = _str_req(body, "platforms")
    posted_at = _str_opt(body, "posted_at")
    result = call.app.core.mark_posted(who, call.ref("ref"), call.params["number"], platforms, posted_at)
    return _json_reply(200, result)


def h_wrong_list(call: Call) -> Reply:
    return _json_reply(200, call.app.core.wrong_guesses(call.who, call.ref("ref")))


def h_wrong_add(call: Call) -> Reply:
    return _json_reply(200, call.app.core.add_wrong_guess(call.who, call.ref("ref"), _str_req(call.body(), "text")))


def h_wrong_remove(call: Call) -> Reply:
    text = _str_req(call.body(), "text")
    return _json_reply(200, call.app.core.remove_wrong_guess(call.who, call.ref("ref"), text))


def h_leak_check(call: Call) -> Reply:
    body = call.body()
    ref = _ref_req(body, "riddle")
    text = _str_req(body, "text")
    return _json_reply(200, call.app.core.check_text(call.who, ref, text))


# ---- handlers: changes ------------------------------------------------------------------------

def h_changes(call: Call) -> Reply:
    ref = call.query_str("riddle")
    return _json_reply(200, call.app.core.pending_changes(call.who, _ref(ref) if ref is not None else None))


def h_accept(call: Call) -> Reply:
    return _json_reply(200, call.app.core.accept_change(call.who, call.path_int("change_id")))


def h_reject(call: Call) -> Reply:
    return _json_reply(200, call.app.core.reject_change(call.who, call.path_int("change_id")))


# ---- handlers: AI and chat --------------------------------------------------------------------

def h_ai_edit(call: Call) -> Reply:
    ai, _ = _ready(call)
    body = call.body()
    action = _str_req(body, "action")
    return _json_reply(200, ai.edit(call.who, _ref_req(body, "riddle"), action, _str_opt(body, "selection")))


def h_ai_translate(call: Call) -> Reply:
    ai, _ = _ready(call)
    body = call.body()
    return _json_reply(200, ai.translate(call.who, _ref_req(body, "riddle"), _str_req(body, "language")))


def h_ai_generate(call: Call) -> Reply:
    ai, _ = _ready(call)
    body = call.body()
    drafts = ai.generate(call.who, language=_str_req(body, "language"), count=_int_or(body, "count", 5),
                         theme=_str_or(body, "theme", ""), difficulty=_int_opt(body, "difficulty"))
    return _json_reply(200, drafts)


def h_ai_rate(call: Call) -> Reply:
    ai, _ = _ready(call)
    return _json_reply(200, ai.rate(call.who, _ref_req(call.body(), "riddle")))


def h_ai_guesses(call: Call) -> Reply:
    ai, _ = _ready(call)
    body = call.body()
    return _json_reply(200, ai.guesses(call.who, _ref_req(body, "riddle"), _int_or(body, "count", 5)))


def h_ai_cast(call: Call) -> Reply:
    ai, _ = _ready(call)
    return _json_reply(200, ai.cast_draft(call.who, _ref_req(call.body(), "riddle")))


def h_chat(call: Call) -> Reply:
    _, chat = _ready(call)
    body = call.body()
    reply = chat.send(call.who, _str_req(body, "message"), session_id=_int_opt(body, "session_id"),
                      riddle_id=_int_opt(body, "riddle_id"))
    return _json_reply(200, reply)


def h_chat_sessions(call: Call) -> Reply:
    _ready(call)
    return _json_reply(200, call.app.core.sessions(call.who))


def h_chat_session(call: Call) -> Reply:
    _ready(call)
    return _json_reply(200, call.app.core.messages(call.who, call.path_int("session_id")))


# ---- handlers: import, export, backup ---------------------------------------------------------

def h_import(call: Call) -> Reply:
    who = call.who
    who.require(SCOPE_WRITE)
    from . import importers

    return _json_reply(200, importers.import_all(call.app.core, who, call.app.videos_dir, call.app.cast_dir))


def h_export_answers(call: Call) -> Reply:
    from . import exporters

    text = exporters.export_answers_md(call.app.core, call.who)
    return Reply(200, text.encode("utf-8"), MARKDOWN_TYPE)


def h_export_cast(call: Call) -> Reply:
    from . import exporters

    series = _one_of(call.query_str("series"), ("t", "e"), "series")
    if series is None:
        raise Invalid("series is required (t or e)")
    return _json_reply(200, exporters.export_cast_json(call.app.core, call.who, series))


def h_backup(call: Call) -> Reply:
    path = call.app.core.backup(call.who, _backup_folder())
    return _json_reply(200, {"file": path.name})


# ---- handlers: static UI ----------------------------------------------------------------------

def _ui_reply(name: str) -> Reply:
    if not UI_NAME.fullmatch(name):
        raise ApiError(404, "not_found", "no such file")
    root = UI_DIR.resolve()
    target = (root / name).resolve()
    if target.parent != root or not target.is_file():
        raise ApiError(404, "not_found", "no such file")
    headers = (("Content-Security-Policy", HTML_CSP),) if target.suffix == ".html" else ()
    return Reply(200, target.read_bytes(), UI_TYPES[target.suffix], headers)


def h_index(call: Call) -> Reply:
    return _ui_reply("index.html")


def h_ui(call: Call) -> Reply:
    return _ui_reply(call.params["name"])


# ---- handlers: MCP over HTTP ------------------------------------------------------------------

def _authenticate(headers: Mapping[str, str], tokens: TokenStore) -> Principal:
    scheme, _, token = (headers.get("authorization") or "").partition(" ")
    principal = tokens.verify(token.strip()) if scheme.lower() == "bearer" else None
    if principal is None:
        raise ApiError(401, "unauthorized", "missing or invalid token")
    return principal


def _origin_ok(headers: Mapping[str, str]) -> bool:
    """An Origin header, if sent, must be the server's own origin or a loopback origin (DNS rebinding)."""
    origin = headers.get("origin")
    if origin is None:
        return True
    try:
        parts = urlsplit(origin.strip())
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    same = parts.netloc.lower() == (headers.get("host") or "").strip().lower()
    return same or (parts.hostname or "") in LOOPBACK_NAMES


def _media_type(headers: Mapping[str, str]) -> str:
    return (headers.get("content-type") or "").split(";", 1)[0].strip().lower()


def h_mcp(call: Call) -> Reply:
    hook = call.app.mcp_handler
    if hook is None:
        raise ApiError(404, "not_found", "no such route")
    if not _origin_ok(call.headers):
        raise ApiError(403, "forbidden", "origin not allowed")
    if _media_type(call.headers) != "application/json":
        raise ApiError(415, "unsupported_media_type", "Content-Type must be application/json")
    who = _authenticate(call.headers, call.app.tokens)
    status, body = hook(call.raw, who)
    return Reply(status, body)


def h_mcp_refused(call: Call) -> Reply:
    """GET and DELETE on /mcp: this server does not open a stream or end a session."""
    return replace(_error_reply(405, "method_not_allowed", "method not allowed"), headers=(("Allow", "POST"),))


# ---- routing ----------------------------------------------------------------------------------

def _route(method: str, template: str, handler: Handler, *, auth: bool = True, body: bool = False) -> Route:
    parts = re.split(r"\{(\w+)\}", template)
    regex = "".join(f"(?P<{p}>[^/]+)" if i % 2 else re.escape(p) for i, p in enumerate(parts))
    return Route(method, template, handler, re.compile(f"^{regex}$"), auth, body)


ROUTES: tuple[Route, ...] = (
    _route("GET", "/", h_index, auth=False),
    _route("GET", "/ui/{name}", h_ui, auth=False),
    _route("GET", API + "/health", h_health, auth=False),
    _route("GET", API + "/me", h_me),
    _route("GET", API + "/stats", h_stats),
    _route("GET", API + "/riddles", h_list),
    _route("POST", API + "/riddles", h_create, body=True),
    _route("GET", API + "/riddles/next", h_next),
    _route("POST", API + "/riddles/find-duplicates", h_duplicates, body=True),
    _route("GET", API + "/riddles/{ref}", h_get),
    _route("PATCH", API + "/riddles/{ref}", h_patch, body=True),
    _route("DELETE", API + "/riddles/{ref}", h_delete),
    _route("POST", API + "/riddles/{ref}/undelete", h_undelete),
    _route("GET", API + "/riddles/{ref}/versions", h_versions),
    _route("POST", API + "/riddles/{ref}/restore/{version_id}", h_restore),
    _route("GET", API + "/riddles/{ref}/checks", h_checks),
    _route("GET", API + "/riddles/{ref}/cast", h_get_cast),
    _route("PUT", API + "/riddles/{ref}/cast", h_put_cast, body=True),
    _route("GET", API + "/riddles/{ref}/export", h_export),
    _route("GET", API + "/riddles/{ref}/episodes", h_episodes),
    _route("POST", API + "/riddles/{ref}/episodes", h_record_episode, body=True),
    _route("POST", API + "/riddles/{ref}/episodes/{number}/posted", h_posted, body=True),
    _route("GET", API + "/riddles/{ref}/wrong-guesses", h_wrong_list),
    _route("POST", API + "/riddles/{ref}/wrong-guesses", h_wrong_add, body=True),
    _route("DELETE", API + "/riddles/{ref}/wrong-guesses", h_wrong_remove, body=True),
    _route("POST", API + "/leak-check", h_leak_check, body=True),
    _route("GET", API + "/changes", h_changes),
    _route("POST", API + "/changes/{change_id}/accept", h_accept),
    _route("POST", API + "/changes/{change_id}/reject", h_reject),
    _route("POST", API + "/ai/edit", h_ai_edit, body=True),
    _route("POST", API + "/ai/translate", h_ai_translate, body=True),
    _route("POST", API + "/ai/generate", h_ai_generate, body=True),
    _route("POST", API + "/ai/rate", h_ai_rate, body=True),
    _route("POST", API + "/ai/guesses", h_ai_guesses, body=True),
    _route("POST", API + "/ai/cast", h_ai_cast, body=True),
    _route("POST", API + "/chat", h_chat, body=True),
    _route("GET", API + "/chat/sessions", h_chat_sessions),
    _route("GET", API + "/chat/sessions/{session_id}", h_chat_session),
    _route("POST", API + "/import", h_import),
    _route("GET", API + "/export/answers-md", h_export_answers),
    _route("GET", API + "/export/cast-json", h_export_cast),
    _route("POST", API + "/backup", h_backup),
    _route("POST", MCP_PATH, h_mcp, auth=False, body=True),
    _route("GET", MCP_PATH, h_mcp_refused, auth=False),
    _route("DELETE", MCP_PATH, h_mcp_refused, auth=False),
)


def _match(method: str, path: str) -> tuple[Route, dict[str, str]]:
    """First route whose path and method both match. 405 if only the path matches, else 404."""
    path_seen = False
    for route in ROUTES:
        found = route.pattern.match(path)
        if found is None:
            continue
        path_seen = True
        if route.method == method:
            return route, dict(found.groupdict())
    if path_seen:
        raise ApiError(405, "method_not_allowed", "method not allowed")
    raise ApiError(404, "not_found", "no such route")


class _Handler(BaseHTTPRequestHandler):
    app: App
    server_version = "riddles"
    sys_version = ""
    timeout = 15

    def log_message(self, format: str, *args: Any) -> None:
        """Request logging is done in _send, with method, route template and status only."""
        del format, args

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:
        self._dispatch("OPTIONS")

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Base-class errors (bad request line, unknown method) use the same JSON shape."""
        del explain
        error = "not_implemented" if code == 501 else "bad_request"
        self._send(_error_reply(code, error, "request rejected"), "-", "-")

    def _dispatch(self, method: str) -> None:
        reply, template = self._respond(method)
        self._send(reply, method, template)

    def _respond(self, method: str) -> tuple[Reply, str]:
        template = "-"
        try:
            if not self._allowed_host():
                self.close_connection = True
                raise ApiError(403, "forbidden", "host not allowed")
            split = urlsplit(self.path)
            route, params = _match(method, unquote(split.path))
            template = route.template
            raw = self._read_body(route.body)
            headers = {name.lower(): value for name, value in self.headers.items()}
            principal = _authenticate(headers, self.app.tokens) if route.auth else None
            call = Call(self.app, principal, params, parse_qs(split.query, keep_blank_values=True), raw, headers)
            return route.handler(call), template
        except ApiError as exc:
            return _error_reply(exc.status, exc.code, exc.message), template
        except RiddleError as exc:
            return _error_reply(exc.code, _snake(type(exc).__name__), str(exc)), template
        except Exception as exc:  # the class name only: messages and tracebacks can carry riddle data
            _LOG.error("unhandled %s on %s", type(exc).__name__, template)
            return _error_reply(500, "internal", "internal error"), template

    def _allowed_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            name = host[: host.find("]") + 1] if "]" in host else ""
        else:
            name = host.split(":", 1)[0] if host.count(":") == 1 else host
        return name in ALLOWED_HOSTS

    def _read_body(self, needed: bool) -> bytes:
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            raise ApiError(411, "length_required", "send Content-Length; chunked bodies are not supported")
        value = self.headers.get("Content-Length")
        if value is None:
            if needed:
                raise ApiError(411, "length_required", "Content-Length is required")
            return b""
        text = value.strip()
        if not re.fullmatch(r"[0-9]{1,12}", text):
            raise ApiError(400, "bad_request", "Content-Length must be a number")
        length = int(text)
        if length > MAX_BODY:
            self.close_connection = True
            raise ApiError(413, "payload_too_large", "body is over 1 MB")
        return self.rfile.read(length) if length else b""

    def _send(self, reply: Reply, method: str, template: str) -> None:
        _LOG.info("%s %s %s", method, template, reply.status)
        try:
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.content_type)
            self.send_header("Content-Length", str(len(reply.body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in reply.headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(reply.body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True


def _bind(app: App) -> type[_Handler]:
    state = app

    class Bound(_Handler):
        app = state

    return Bound


def make_server(core: Core, tokens: TokenStore, ai: Ai | None = None, chat: Chat | None = None,
                host: str = "127.0.0.1", port: int = 0, videos_dir: Path | None = None,
                cast_dir: Path | None = None, mcp_handler: McpHandler | None = None) -> ThreadingHTTPServer:
    app = App(core, tokens, ai, chat, videos_dir or DEFAULT_VIDEOS, cast_dir or DEFAULT_CAST, mcp_handler)
    return ThreadingHTTPServer((host, port), _bind(app))


def serve(core: Core, tokens: TokenStore, ai: Ai | None, chat: Chat | None, host: str, port: int,
          videos_dir: Path | None = None, cast_dir: Path | None = None,
          mcp_handler: McpHandler | None = None) -> None:
    server = make_server(core, tokens, ai, chat, host, port, videos_dir, cast_dir, mcp_handler)
    print(f"riddle manager on http://{host}:{server.server_address[1]}/")
    try:
        server.serve_forever()
    finally:
        server.server_close()
