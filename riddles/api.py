"""REST API and static UI for the Riddle Manager.

Every route calls Core (or an allowed module) with the caller's Principal.

Gotchas:
- Bearer tokens are checked by TokenStore.verify. The Principal goes to every Core call, so core.py enforces scopes.
- The Host header must be localhost, 127.0.0.1, [::1] or a name in RIDDLES_PUBLIC_HOSTS (any port). That stops
  DNS rebinding. No CORS headers are ever sent.
- Error bodies carry only a code and a message. Tracebacks and riddle data are never logged or returned.
- The UI is read from riddles/ui/ through a name allow-list. Missing files are 404.
- Query and path ints are validated here (422). Core still checks everything else.
- POST /mcp is MCP over HTTP. This module never imports mcp: the server gets a `mcp_handler` hook from cli.py.
  Without the hook /mcp is 404. The Origin header must be same-origin, loopback or a public host, or the request is 403.
- Limits (constants below): per token principal, a general limit and a stricter leak-check limit (429 with
  Retry-After); per client address, a lockout after repeated failed token checks, on every route.
  The client address is the TCP peer unless RIDDLES_TRUST_PROXY=1 and the peer is loopback (the tunnel runs on this
  host): then it is CF-Connecting-IP. From any other peer that header is ignored.
- A route that takes no body (every GET, and the open routes `/`, `/ui/*`, `/healthz`) answers 400 to any
  Transfer-Encoding or non-zero Content-Length without reading, so no one can hold a thread without a token.
- Token and limit checks run before the body is read. Every request has an overall deadline (REQUEST_DEADLINE)
  from the first read to the end of the body, and at most MAX_CONNECTIONS connections are served at once (extra
  ones get an immediate 503).
- The in-memory UI token that `riddles serve` prints is refused when the request carries CF-Access-Client-Id or
  CF-Connecting-IP or a Host that is not loopback (`_edge_request`), so it cannot work through the tunnel.
- GET /healthz is open and returns {"status": "ok"} only.
"""
from __future__ import annotations

import io
import ipaddress
import json
import logging
import re
import socket
import threading
import time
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
from .tokens import RateLimiter, TokenStore

if TYPE_CHECKING:
    from .ai import Ai
    from .chat import Chat

API = "/api/v1"
MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"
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
HTML_CSP = "default-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})
LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})
PUBLIC_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*")
DEFAULT_VIDEOS = Path.home() / "riddle-videos"
DEFAULT_CAST = Path.home() / "foreAcn" / "lab" / "t3-flow-video-assistant" / "formats" / "horror-riddle"
CREATE_FIELDS = frozenset({"language", "text", "code", "answer", "aliases", "tags", "difficulty", "theme",
                           "status", "source", "notes", "reason"})
STRING_FIELDS = frozenset({"language", "text", "code", "answer", "theme", "status", "source", "notes", "reason"})
LIST_FIELDS = frozenset({"aliases", "tags"})

# Limits. Per token principal unless noted. Changing one changes the docs in docs/riddle-manager.md too.
RATE_LIMIT = 120  # requests per window across the REST API and /mcp
RATE_WINDOW = 60.0
LEAK_RATE_LIMIT = 30  # leak checks (REST and MCP check_text_for_leaks), on top of RATE_LIMIT
LEAK_RATE_WINDOW = 60.0
AUTH_FAILURE_LIMIT = 5  # failed token checks per client address...
AUTH_FAILURE_WINDOW = 300.0
LOCKOUT_SECONDS = 300.0  # ...lock that address out on every route for this long
READ_TIMEOUT = 15  # seconds per socket read (slowloris)
REQUEST_DEADLINE = 30.0  # seconds from the first read to the end of the body, however slowly the client sends
MAX_CONNECTIONS = 64  # connections served at once; more get an immediate 503
BUSY_BODY = b'{"error":{"code":"busy","message":"too many connections; retry"}}'
BUSY_REPLY = (b"HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\nContent-Length: "
              + str(len(BUSY_BODY)).encode("ascii") + b"\r\nConnection: close\r\n\r\n" + BUSY_BODY)
LEAK_TOOL = "check_text_for_leaks"

_LOG = logging.getLogger("riddles.api")

# (JSON-RPC body, caller) -> (HTTP status, reply bytes). Provided by cli.py, which may import mcp.
McpHandler = Callable[[bytes, Principal], tuple[int, bytes]]


class ApiError(Exception):
    """An error raised by the API layer itself (auth, host, body, route, AI not configured, limits)."""

    def __init__(self, status: int, code: str, message: str,
                 headers: tuple[tuple[str, str], ...] = ()) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers


@dataclass(frozen=True)
class Reply:
    status: int
    body: bytes
    content_type: str = JSON_TYPE
    headers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Throttles:
    """Rate and lockout state. make_server builds one per server, so servers never share counts."""
    general: RateLimiter
    leak: RateLimiter
    failures: RateLimiter
    lockouts: RateLimiter


@dataclass(frozen=True)
class App:
    core: Core
    tokens: TokenStore
    ai: Ai | None
    chat: Chat | None
    videos_dir: Path
    cast_dir: Path
    throttles: Throttles
    mcp_handler: McpHandler | None = None
    public_hosts: frozenset[str] = frozenset()
    trust_proxy: bool = False
    request_deadline: float = REQUEST_DEADLINE


@dataclass(frozen=True)
class Call:
    app: App
    principal: Principal | None
    params: Mapping[str, str]
    query: Mapping[str, list[str]]
    raw: bytes
    headers: Mapping[str, str]  # lower-case names
    client: str  # the address the limits key on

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
# Checks that need only the headers. Run first, before authentication and before the body is read.
Precheck = Callable[[Mapping[str, str], App], None]


@dataclass(frozen=True)
class Route:
    method: str
    template: str
    handler: Handler
    pattern: re.Pattern[str]
    auth: bool
    body: bool
    leak: bool  # counts against the stricter leak-check limit
    precheck: Precheck | None = None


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


def h_healthz(call: Call) -> Reply:
    """For the tunnel and the edge: says the process answers. Nothing about the data or the version."""
    return _json_reply(200, {"status": "ok"})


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
    if call.query_bool("items"):  # with ids, so a guess can be removed without comparing its text
        return _json_reply(200, call.app.core.wrong_guess_items(call.who, call.ref("ref")))
    return _json_reply(200, call.app.core.wrong_guesses(call.who, call.ref("ref")))


def h_wrong_add(call: Call) -> Reply:
    return _json_reply(200, call.app.core.add_wrong_guess(call.who, call.ref("ref"), _str_req(call.body(), "text")))


def h_wrong_remove(call: Call) -> Reply:
    """By `id` (preferred) or by `text`. The same answer whether or not a guess was removed."""
    body = call.body()
    guess_id = _int_opt(body, "id")
    guess: int | str = guess_id if guess_id is not None else _str_req(body, "text")
    return _json_reply(200, call.app.core.remove_wrong_guess(call.who, call.ref("ref"), guess))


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

def _host_name(host: str) -> str:
    """The name part of a Host header value: lower-case, without the port."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[: host.find("]") + 1] if "]" in host else ""
    return host.split(":", 1)[0] if host.count(":") == 1 else host


def _edge_request(headers: Mapping[str, str]) -> bool:
    """True when the request did not come straight to the loopback listener: it carries an edge header or its Host
    is not a loopback name. The in-memory UI token is refused for such a request."""
    if "cf-access-client-id" in headers or "cf-connecting-ip" in headers:
        return True
    return _host_name(headers.get("host") or "") not in ALLOWED_HOSTS


def _authenticate(headers: Mapping[str, str], app: App, client: str) -> Principal:
    scheme, _, token = (headers.get("authorization") or "").partition(" ")
    principal = (app.tokens.verify(token.strip(), allow_ephemeral=not _edge_request(headers))
                 if scheme.lower() == "bearer" else None)
    if principal is None:
        _record_failure(app.throttles, client)
        raise ApiError(401, "unauthorized", "missing or invalid token")
    return principal


def _record_failure(throttles: Throttles, client: str) -> None:
    """The failure that fills the window starts the lockout. Only token checks count, never a valid token."""
    throttles.failures.allow(client)
    if throttles.failures.retry_after(client):
        throttles.lockouts.allow(client)


def _refuse_locked(throttles: Throttles, client: str) -> None:
    """Checked before routing, so a locked address gets 429 on every route, even with a valid token."""
    wait = throttles.lockouts.retry_after(client)
    if wait:
        raise _limited(wait, "too many failed sign-ins; try again later")


def _limited(retry_after: int, message: str) -> ApiError:
    return ApiError(429, "rate_limited", message, (("Retry-After", str(retry_after)),))


def _admit(app: App, who: Principal, *, leak: bool) -> None:
    """Every call counts against the general limit. A leak check also counts against the stricter one."""
    throttles = app.throttles
    if not throttles.general.allow(who.name):
        raise _limited(throttles.general.retry_after(who.name), "too many requests; slow down")
    if leak:
        _admit_leak(app, who)


def _admit_leak(app: App, who: Principal) -> None:
    throttles = app.throttles
    if not throttles.leak.allow(who.name):
        raise _limited(throttles.leak.retry_after(who.name), "too many leak checks; slow down")


def _mcp_tool(raw: bytes) -> str | None:
    """The tool name of a JSON-RPC tools/call message, or None. Same parse as mcp.handle_http."""
    try:
        message = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(message, dict) or message.get("method") != "tools/call":
        return None
    params = message.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    return name if isinstance(name, str) else None


def _origin_ok(headers: Mapping[str, str], public_hosts: frozenset[str]) -> bool:
    """An Origin header, if sent, must be the server's own origin, loopback or a public host (DNS rebinding)."""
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
    host = parts.hostname or ""
    return same or host in LOOPBACK_NAMES or host in public_hosts


def _media_type(headers: Mapping[str, str]) -> str:
    return (headers.get("content-type") or "").split(";", 1)[0].strip().lower()


def _mcp_precheck(headers: Mapping[str, str], app: App) -> None:
    if app.mcp_handler is None:
        raise ApiError(404, "not_found", "no such route")
    if not _origin_ok(headers, app.public_hosts):
        raise ApiError(403, "forbidden", "origin not allowed")
    if _media_type(headers) != "application/json":
        raise ApiError(415, "unsupported_media_type", "Content-Type must be application/json")


def h_mcp(call: Call) -> Reply:
    """Already authenticated and counted against the general limit, before the body was read. Only which tool the
    body calls is left: a leak check also counts against the stricter limit."""
    hook = call.app.mcp_handler
    if hook is None:
        raise ApiError(404, "not_found", "no such route")
    who = call.who
    if _mcp_tool(call.raw) == LEAK_TOOL:
        _admit_leak(call.app, who)
    status, body = hook(call.raw, who)
    return Reply(status, body)


def h_mcp_refused(call: Call) -> Reply:
    """GET and DELETE on /mcp: this server does not open a stream or end a session."""
    return replace(_error_reply(405, "method_not_allowed", "method not allowed"), headers=(("Allow", "POST"),))


# ---- routing ----------------------------------------------------------------------------------

def _route(method: str, template: str, handler: Handler, *, auth: bool = True, body: bool = False,
           leak: bool = False, precheck: Precheck | None = None) -> Route:
    parts = re.split(r"\{(\w+)\}", template)
    regex = "".join(f"(?P<{p}>[^/]+)" if i % 2 else re.escape(p) for i, p in enumerate(parts))
    return Route(method, template, handler, re.compile(f"^{regex}$"), auth, body, leak, precheck)


ROUTES: tuple[Route, ...] = (
    _route("GET", "/", h_index, auth=False),
    _route("GET", "/ui/{name}", h_ui, auth=False),
    _route("GET", API + "/health", h_health, auth=False),
    _route("GET", HEALTH_PATH, h_healthz, auth=False),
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
    _route("POST", API + "/leak-check", h_leak_check, body=True, leak=True),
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
    _route("POST", MCP_PATH, h_mcp, body=True, precheck=_mcp_precheck),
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


class _DeadlineReader(io.RawIOBase):
    """Reads the socket, but never past `deadline` (a time.monotonic value). Each recv waits at most READ_TIMEOUT
    and at most what is left, so a client that sends a byte at a time cannot hold the connection past the deadline."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        super().__init__()
        self._sock = sock
        self.deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("request deadline passed")
        self._sock.settimeout(min(float(READ_TIMEOUT), left))
        return self._sock.recv_into(buffer)


class _Handler(BaseHTTPRequestHandler):
    app: App
    server_version = "riddles"
    sys_version = ""
    timeout = READ_TIMEOUT  # socket timeout: a client that stops sending is dropped after this many seconds
    _reader: _DeadlineReader

    def setup(self) -> None:
        super().setup()
        self._reader = _DeadlineReader(self.connection, time.monotonic() + self.app.request_deadline)
        self.rfile.close()
        self.rfile = io.BufferedReader(self._reader)

    def handle_one_request(self) -> None:
        self._reader.deadline = time.monotonic() + self.app.request_deadline
        super().handle_one_request()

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
            client = self._client_address()
            _refuse_locked(self.app.throttles, client)
            split = urlsplit(self.path)
            route, params = _match(method, unquote(split.path))
            template = route.template
            headers = {name.lower(): value for name, value in self.headers.items()}
            principal = None
            # Everything that needs only the headers happens before the body is read, so a caller that is not
            # allowed in (or is over a limit) cannot make this thread wait for a body.
            if route.precheck is not None:
                route.precheck(headers, self.app)
            if route.auth:
                principal = _authenticate(headers, self.app, client)
                _admit(self.app, principal, leak=route.leak)
            raw = self._read_body(route.body)
            call = Call(self.app, principal, params, parse_qs(split.query, keep_blank_values=True), raw, headers,
                        client)
            return route.handler(call), template
        except ApiError as exc:
            self.close_connection = True  # a refusal may come before the body is read: never parse it as a request
            return replace(_error_reply(exc.status, exc.code, exc.message), headers=exc.headers), template
        except RiddleError as exc:
            return _error_reply(exc.code, _snake(type(exc).__name__), str(exc)), template
        except Exception as exc:  # the class name only: messages and tracebacks can carry riddle data
            _LOG.error("unhandled %s on %s", type(exc).__name__, template)
            return _error_reply(500, "internal", "internal error"), template

    def _allowed_host(self) -> bool:
        name = _host_name(self.headers.get("Host") or "")
        return name in ALLOWED_HOSTS or name in self.app.public_hosts

    def _client_address(self) -> str:
        return _trusted_client(str(self.client_address[0]), self.headers.get("CF-Connecting-IP") or "",
                               self.app.trust_proxy)

    def _read_body(self, needed: bool) -> bytes:
        if not needed:
            # A route that takes no body never reads one: an unauthenticated caller could otherwise hold the thread
            # while a body trickles in. Any Transfer-Encoding or non-zero Content-Length is refused before a read.
            if self.headers.get("Transfer-Encoding") or not re.fullmatch(
                    r"0{1,12}", (self.headers.get("Content-Length") or "0").strip()):
                raise ApiError(400, "bad_request", "this route takes no body")
            return b""
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            raise ApiError(411, "length_required", "send Content-Length; chunked bodies are not supported")
        value = self.headers.get("Content-Length")
        if value is None:
            raise ApiError(411, "length_required", "Content-Length is required")
        text = value.strip()
        if not re.fullmatch(r"[0-9]{1,12}", text):
            raise ApiError(400, "bad_request", "Content-Length must be a number")
        length = int(text)
        if length > MAX_BODY:
            self.close_connection = True
            raise ApiError(413, "payload_too_large", "body is over 1 MB")
        try:
            return self.rfile.read(length) if length else b""
        except TimeoutError:
            self.close_connection = True
            raise ApiError(408, "request_timeout", "the request body took too long") from None

    def _send(self, reply: Reply, method: str, template: str) -> None:
        # Health probes are frequent and carry nothing, so they log at debug only.
        _LOG.log(logging.DEBUG if template == HEALTH_PATH else logging.INFO, "%s %s %s", method, template, reply.status)
        try:
            self.connection.settimeout(READ_TIMEOUT)  # the reader may have left a short one
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.content_type)
            self.send_header("Content-Length", str(len(reply.body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for name, value in reply.headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(reply.body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True


def _trusted_client(peer: str, forwarded: str, trust_proxy: bool) -> str:
    """The address the limits key on: the TCP peer. With RIDDLES_TRUST_PROXY=1 and a loopback peer (the tunnel runs
    on this host) it is the CF-Connecting-IP value instead, if that is an IP. From any other peer the header is
    ignored, because anyone who can reach the port could send it."""
    if not trust_proxy:
        return peer
    try:
        if not ipaddress.ip_address(peer.split("%", 1)[0]).is_loopback:
            return peer
        return str(ipaddress.ip_address(forwarded.strip()))
    except ValueError:
        return peer


class _Server(ThreadingHTTPServer):
    """ThreadingHTTPServer with a cap on connections served at once. A connection over the cap gets a 503 and is
    closed at once, so a flood of idle connections cannot use up every thread."""

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler], max_connections: int,
                 listen_socket: socket.socket | None = None) -> None:
        self._slots = threading.BoundedSemaphore(max_connections)
        # Connections in flight and the last time one started or ended, for the idle stop (see serve).
        self._count_lock = threading.Lock()
        self.active = 0
        self.last_activity = time.monotonic()
        if listen_socket is None:
            super().__init__(address, handler)
            return
        # A socket already listening (launchd's Sockets key): use it instead of binding a new one.
        super().__init__(address, handler, bind_and_activate=False)
        self.socket.close()
        self.socket = listen_socket
        self.server_address = listen_socket.getsockname()

    def is_idle_for(self, seconds: float) -> bool:
        """True when no connection is open and none has started or ended for `seconds`."""
        with self._count_lock:
            return self.active == 0 and time.monotonic() - self.last_activity >= seconds

    def _touch(self, delta: int) -> None:
        with self._count_lock:
            self.active += delta
            self.last_activity = time.monotonic()

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            try:
                request.settimeout(1.0)
                request.sendall(BUSY_REPLY)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        self._touch(1)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._touch(-1)
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._touch(-1)
            self._slots.release()


def _bind(app: App) -> type[_Handler]:
    state = app

    class Bound(_Handler):
        app = state

    return Bound


def parse_public_hosts(text: str) -> frozenset[str]:
    """RIDDLES_PUBLIC_HOSTS: comma-separated host names. Trimmed and lower-cased. Empty or invalid entries
    (schemes, ports, paths, wildcards) are ignored."""
    names = (part.strip().lower() for part in text.split(","))
    return frozenset(name for name in names if PUBLIC_HOST.fullmatch(name))


def make_server(core: Core, tokens: TokenStore, ai: Ai | None = None, chat: Chat | None = None,
                host: str = "127.0.0.1", port: int = 0, videos_dir: Path | None = None,
                cast_dir: Path | None = None, mcp_handler: McpHandler | None = None,
                public_hosts: frozenset[str] = frozenset(), trust_proxy: bool = False,
                clock: Callable[[], float] = time.monotonic, request_deadline: float = REQUEST_DEADLINE,
                max_connections: int = MAX_CONNECTIONS,
                listen_socket: socket.socket | None = None) -> _Server:
    throttles = Throttles(
        general=RateLimiter(RATE_LIMIT, RATE_WINDOW, clock),
        leak=RateLimiter(LEAK_RATE_LIMIT, LEAK_RATE_WINDOW, clock),
        failures=RateLimiter(AUTH_FAILURE_LIMIT, AUTH_FAILURE_WINDOW, clock),
        lockouts=RateLimiter(1, LOCKOUT_SECONDS, clock),
    )
    app = App(core, tokens, ai, chat, videos_dir or DEFAULT_VIDEOS, cast_dir or DEFAULT_CAST, throttles,
              mcp_handler, public_hosts, trust_proxy, request_deadline)
    return _Server((host, port), _bind(app), max_connections, listen_socket)


def _stop_when_idle(server: _Server, idle_exit: float) -> None:
    """Stop serving once the server has been idle for `idle_exit` seconds. The process then exits; launchd starts
    it again on the next connection."""
    while not server.is_idle_for(idle_exit):
        time.sleep(min(1.0, idle_exit))
    server.shutdown()


def serve(core: Core, tokens: TokenStore, ai: Ai | None, chat: Chat | None, host: str, port: int,
          videos_dir: Path | None = None, cast_dir: Path | None = None,
          mcp_handler: McpHandler | None = None, public_hosts: frozenset[str] = frozenset(),
          trust_proxy: bool = False, listen_socket: socket.socket | None = None, idle_exit: float = 0) -> None:
    server = make_server(core, tokens, ai, chat, host, port, videos_dir, cast_dir, mcp_handler, public_hosts,
                         trust_proxy, listen_socket=listen_socket)
    print(f"riddle manager on http://{host}:{server.server_address[1]}/")
    if idle_exit > 0:
        threading.Thread(target=_stop_when_idle, args=(server, idle_exit), daemon=True, name="riddles-idle").start()
    try:
        server.serve_forever()
    finally:
        server.server_close()
