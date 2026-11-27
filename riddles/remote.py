"""HTTP client for the Riddle Manager REST API. Same methods as core.Core, so MCP can run without the database.

Gotchas:
- The bearer token decides the scopes. The `who` argument is accepted and ignored.
- The token goes only in the Authorization header. It is never logged, never put in a URL and never shown in an error.
- Redirects are refused, not followed. Plain http is allowed only for loopback hosts (127.0.0.1, localhost, ::1).
  https is allowed for loopback hosts and for hosts listed in RIDDLES_REMOTE_HOSTS (comma-separated, exact match,
  case-insensitive, no wildcards). URLs with userinfo (user:pass@) are refused.
- Error replies become RiddleError subclasses that carry the server's message only.
"""
from __future__ import annotations

import http.client
import json
import os
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from http.client import HTTPMessage
from typing import IO, Any
from urllib.parse import quote, urlencode, urlsplit

from .models import Conflict, Forbidden, Invalid, NotFound, Principal, RiddleError, with_scopes

Row = dict[str, Any]
Ref = int | str

API = "/api/v1"
REMOTE_HOSTS_ENV = "RIDDLES_REMOTE_HOSTS"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
UNREACHABLE = "cannot reach the Riddle Manager server"
BAD_REPLY = "unexpected reply from the Riddle Manager server"
MAX_MESSAGE = 500


def _remote_hosts() -> frozenset[str]:
    """The allow-list from RIDDLES_REMOTE_HOSTS. Entries are trimmed and lower-cased; empty entries are ignored."""
    raw = os.environ.get(REMOTE_HOSTS_ENV, "")
    return frozenset(entry.strip().lower() for entry in raw.split(",") if entry.strip())


def _check_base_url(base_url: str) -> str:
    parts = urlsplit(base_url)
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise Invalid("the base URL must be the server root, with no path, query or fragment")
    if parts.username is not None or parts.password is not None:
        raise Invalid("the base URL must not contain user name or password (userinfo)")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise Invalid("the base URL must be an http or https URL with a host")
    host = parts.hostname.lower()
    if host in LOOPBACK_HOSTS:
        return base_url.rstrip("/")
    if parts.scheme == "http":
        raise Invalid("http is allowed only for loopback hosts (127.0.0.1, localhost, ::1); use https for other hosts")
    if host not in _remote_hosts():
        raise Invalid(f"https is allowed for a non-loopback host only if it is listed in {REMOTE_HOSTS_ENV}")
    return base_url.rstrip("/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Returning None makes urllib raise HTTPError for the 3xx reply instead of following it."""

    def redirect_request(self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str,
                         headers: HTTPMessage, newurl: str) -> urllib.request.Request | None:
        del req, fp, code, msg, headers, newurl
        return None


def _server_message(payload: bytes, status: int) -> str:
    try:
        value = json.loads(payload)
    except ValueError:
        value = None
    error = value.get("error") if isinstance(value, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    if isinstance(message, str) and message:
        return message[:MAX_MESSAGE]
    return f"request failed (HTTP {status})"


def _error_for(status: int, payload: bytes) -> RiddleError:
    if 300 <= status < 400:
        return RiddleError("the server sent a redirect, which is refused")
    if status == 401:
        return Forbidden("invalid token")
    message = _server_message(payload, status)
    if status == 403:
        return Forbidden(message)
    if status == 404:
        return NotFound(message)
    if status == 409:
        return Conflict(message)
    if status == 422:
        return Invalid(message)
    return RiddleError(message)


class _Client:
    """One place that talks HTTP. Callers pass a path under /api/v1 and get the decoded JSON back."""

    def __init__(self, base_url: str, token: str, timeout: float) -> None:
        self._base = _check_base_url(base_url)
        self._token = token
        self._timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def __repr__(self) -> str:
        return f"{type(self).__name__}(base_url={self._base!r})"

    def obj(self, method: str, path: str, body: Mapping[str, Any] | None = None,
            query: Mapping[str, str] | None = None) -> Row:
        value = self.send(method, path, body, query)
        if not isinstance(value, dict):
            raise RiddleError(BAD_REPLY)
        return value

    def arr(self, method: str, path: str, body: Mapping[str, Any] | None = None,
            query: Mapping[str, str] | None = None) -> list[Row]:
        value = self.send(method, path, body, query)
        if not isinstance(value, list):
            raise RiddleError(BAD_REPLY)
        return value

    def send(self, method: str, path: str, body: Mapping[str, Any] | None = None,
             query: Mapping[str, str] | None = None) -> Any:
        url = self._base + API + path
        if query:
            url += "?" + urlencode(query)
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener.open(request, timeout=self._timeout) as reply:
                raw = reply.read()
        except urllib.error.HTTPError as exc:
            try:
                payload = exc.read()
            except OSError:
                payload = b""
            finally:
                exc.close()
            raise _error_for(exc.code, payload) from None
        except (OSError, http.client.HTTPException):  # URLError, timeouts and resets are OSError subclasses
            raise RiddleError(UNREACHABLE) from None
        try:
            return json.loads(raw)
        except ValueError:
            raise RiddleError(BAD_REPLY) from None


def _seg(value: Ref) -> str:
    """One URL path segment, quoted so that no value can change the route."""
    return quote(str(value), safe="")


def _query(**params: str | int | None) -> dict[str, str]:
    return {key: str(value) for key, value in params.items() if value is not None}


class RemoteCore:
    """The Core methods the MCP server uses, over HTTP. Same names, parameters and return shapes as core.Core."""

    def __init__(self, base_url: str, token: str, timeout: float = 20) -> None:
        self._client = _Client(base_url, token, timeout)

    def list_riddles(self, who: Principal, *, language: str | None = None, status: str | None = None,
                     tag: str | None = None, q: str | None = None, limit: int = 100, offset: int = 0) -> Row:
        del who
        query = _query(language=language, status=status, tag=tag, q=q, limit=limit, offset=offset)
        return self._client.obj("GET", "/riddles", query=query)

    def get_riddle(self, who: Principal, ref: Ref) -> Row:
        del who
        return self._client.obj("GET", f"/riddles/{_seg(ref)}")

    def next_riddle(self, who: Principal, language: str | None = None, status: str = "approved") -> Row | None:
        del who
        try:
            return self._client.obj("GET", "/riddles/next", query=_query(language=language, status=status))
        except NotFound:
            return None

    def get_cast(self, who: Principal, ref: Ref) -> Row:
        del who
        return self._client.obj("GET", f"/riddles/{_seg(ref)}/cast")

    def set_cast(self, who: Principal, ref: Ref, cast: Mapping[str, str]) -> Row:
        del who
        return self._client.obj("PUT", f"/riddles/{_seg(ref)}/cast", dict(cast))

    def prompt_export(self, who: Principal, ref: Ref) -> Row:
        del who
        return self._client.obj("GET", f"/riddles/{_seg(ref)}/export")

    def find_duplicates(self, who: Principal, text: str) -> list[Row]:
        del who
        return self._client.arr("POST", "/riddles/find-duplicates", {"text": text})

    def check_text(self, who: Principal, ref: Ref, text: str) -> Row:
        del who
        return self._client.obj("POST", "/leak-check", {"riddle": ref, "text": text})

    def episodes(self, who: Principal, ref: Ref | None = None) -> list[Row]:
        if ref is not None:
            return self._client.arr("GET", f"/riddles/{_seg(ref)}/episodes")
        # No REST route lists every episode, so walk the riddle list (live riddles only) and collect each one's rows.
        rows: list[Row] = []
        offset = 0
        while True:
            page = self.list_riddles(who, limit=500, offset=offset)
            items: list[Row] = page["items"]
            for item in items:
                rows.extend(self._client.arr("GET", f"/riddles/{_seg(item['id'])}/episodes"))
            offset += len(items)
            if not items or offset >= int(page["total"]):
                return rows

    def record_episode(self, who: Principal, ref: Ref, number: str, **fields: Any) -> Row:
        del who
        return self._client.obj("POST", f"/riddles/{_seg(ref)}/episodes", {"number": number, **fields})

    def mark_posted(self, who: Principal, ref: Ref, number: str, platforms: str,
                    posted_at: str | None = None) -> Row:
        del who
        body: dict[str, Any] = {"platforms": platforms}
        if posted_at is not None:
            body["posted_at"] = posted_at
        return self._client.obj("POST", f"/riddles/{_seg(ref)}/episodes/{_seg(number)}/posted", body)

    def create_riddle(self, who: Principal, *, language: str, text: str, code: str = "", answer: str = "",
                      aliases: Sequence[str] = (), tags: Sequence[str] = (), difficulty: int | None = None,
                      theme: str = "", status: str = "draft") -> Row:
        del who
        body: dict[str, Any] = {"language": language, "text": text, "code": code, "answer": answer,
                                "aliases": list(aliases), "tags": list(tags), "theme": theme, "status": status}
        if difficulty is not None:
            body["difficulty"] = difficulty
        return self._client.obj("POST", "/riddles", body)

    def update_riddle(self, who: Principal, ref: Ref, changes: Mapping[str, Any], reason: str = "edited") -> Row:
        del who
        return self._client.obj("PATCH", f"/riddles/{_seg(ref)}", {**changes, "reason": reason})

    def set_status(self, who: Principal, ref: Ref, status: str) -> Row:
        return self.update_riddle(who, ref, {"status": status}, reason=f"status {status}")


class RemoteAi:
    """The AI calls the MCP server uses, over HTTP. The server needs AI and chat configured, else 503 (RiddleError)."""

    def __init__(self, base_url: str, token: str, timeout: float = 120) -> None:
        self._client = _Client(base_url, token, timeout)

    def edit(self, who: Principal, ref: Ref, action: str, selection: str | None = None) -> Row:
        del who
        body: dict[str, Any] = {"riddle": ref, "action": action}
        if selection is not None:
            body["selection"] = selection
        return self._client.obj("POST", "/ai/edit", body)

    def generate(self, who: Principal, *, language: str, count: int = 5, theme: str = "",
                 difficulty: int | None = None) -> list[Row]:
        del who
        body: dict[str, Any] = {"language": language, "count": count, "theme": theme}
        if difficulty is not None:
            body["difficulty"] = difficulty
        return self._client.arr("POST", "/ai/generate", body)


def fetch_principal(base_url: str, token: str, timeout: float = 20) -> Principal:
    """Who the token belongs to, as the server reports it (GET /api/v1/me). Unknown scope names are refused."""
    reply = _Client(base_url, token, timeout).obj("GET", "/me")
    name = reply.get("name")
    scopes = reply.get("scopes")
    if not isinstance(name, str) or not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes):
        raise RiddleError(BAD_REPLY)
    return with_scopes(name, tuple(scopes))
