"""Model backends: a callable that takes a prompt and returns text.

`cli_backend` runs a command that reads the prompt on stdin and prints the reply, for example a local
command-line model you are already signed in to. `shell=True` is on purpose: the command string comes from
the owner's own environment (RIDDLES_AI_CMD), never from a request or from riddle text.

`messages_backend` speaks the Anthropic Messages API (POST {base}/v1/messages), so one adapter serves any
Claude-compatible endpoint. Rules: https only, except loopback hosts (127.0.0.1, localhost, ::1) for tests; the
host must be on the owner's allow-list, loopback is always allowed; no user name, query or fragment in the URL;
redirects are refused; a reply is capped at 1 MiB. Errors never carry the key, the session id, the request body or
the full reply. The key and the session id live only in the closure; they are never stored on an object with a repr.
"""
from __future__ import annotations

import http.client
import json
import re
import subprocess
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from http.client import HTTPMessage
from typing import IO, Any
from urllib.parse import urlsplit

Backend = Callable[[str], str]

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MESSAGES_PATH = "/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
USER_AGENT = "riddle-manager/1"
SESSION_HEADER_PATTERN = re.compile(r"[A-Za-z0-9-]{1,64}")
CLIENT_HEADERS = frozenset({"x-api-key", "anthropic-version", "content-type", "user-agent"})
MAX_REPLY_BYTES = 1024 * 1024
MAX_PROVIDER_MESSAGE = 200


def cli_backend(cmd: str, timeout: int = 300) -> Backend:
    def call(prompt: str) -> str:
        reply = subprocess.run(cmd, shell=True, input=prompt, capture_output=True, text=True, timeout=timeout,
                               check=False)
        if reply.returncode != 0:
            raise RuntimeError(f"model command failed: {reply.stderr[-300:]}")
        return reply.stdout

    return call


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Returning None makes urllib raise HTTPError for the 3xx reply instead of following it."""

    def redirect_request(self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str,
                         headers: HTTPMessage, newurl: str) -> urllib.request.Request | None:
        del req, fp, code, msg, headers, newurl
        return None


def _endpoint(base_url: str, allowed_hosts: frozenset[str]) -> str:
    """The full messages URL for `base_url`. Raises ValueError if the URL is not allowed; it never echoes the URL."""
    parts = urlsplit(base_url)
    if "@" in parts.netloc:
        raise ValueError("the model base URL must not contain a user name or password")
    if parts.query or parts.fragment or "?" in base_url or "#" in base_url:
        raise ValueError("the model base URL must have no query or fragment")
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError("the model base URL must have a host")
    if parts.scheme == "http":
        if host not in LOOPBACK_HOSTS:
            raise ValueError("http is allowed only for loopback hosts (127.0.0.1, localhost, ::1); use https")
    elif parts.scheme != "https":
        raise ValueError("the model base URL must be https")
    if host not in LOOPBACK_HOSTS and host not in allowed_hosts:
        raise ValueError("the model host is not on the allow-list")
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}{MESSAGES_PATH}"


def valid_session_header(name: str) -> bool:
    """True for a header name of 1 to 64 letters, digits or hyphens that this client does not already set."""
    return bool(SESSION_HEADER_PATTERN.fullmatch(name)) and name.lower() not in CLIENT_HEADERS


def _scrub(text: str, secrets: tuple[str, ...]) -> str:
    """Replace every non-empty secret in `text` with a marker."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[removed]")
    return text


def _provider_message(payload: bytes, secrets: tuple[str, ...]) -> str:
    """The provider's error text, with the secrets removed and cut to MAX_PROVIDER_MESSAGE characters."""
    try:
        value = json.loads(payload)
    except ValueError:
        return ""
    error = value.get("error") if isinstance(value, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    if not isinstance(message, str):
        return ""
    return _scrub(message, secrets)[:MAX_PROVIDER_MESSAGE]


def _http_error(status: int, payload: bytes, secrets: tuple[str, ...]) -> RuntimeError:
    if 300 <= status < 400:
        return RuntimeError(f"the model provider sent a redirect (HTTP {status}), which is refused")
    detail = _provider_message(payload, secrets)
    return RuntimeError(f"the model provider returned HTTP {status}" + (f": {detail}" if detail else ""))


def _reply_text(raw: bytes) -> str:
    """Concatenate the text blocks of a Messages API reply. Other block types (thinking, tool use) are skipped."""
    try:
        value = json.loads(raw)
    except ValueError:
        raise RuntimeError("the model provider sent a reply that is not JSON") from None
    blocks = value.get("content") if isinstance(value, dict) else None
    if not isinstance(blocks, list):
        raise RuntimeError("the model provider's reply has no content list")
    return "".join(b["text"] for b in blocks
                   if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))


def messages_backend(base_url: str, model: str, api_key: str, allowed_hosts: frozenset[str], timeout: int = 120,
                     max_tokens: int = 1024, session_header: str = "", user_agent: str = USER_AGENT) -> Backend:
    """A backend for the Anthropic Messages API. Raises ValueError now if the settings are not allowed.

    With `session_header` (for example x-opencode-session) every call sends the same opaque `rm-` id under that name.
    """
    url = _endpoint(base_url, frozenset(h.strip().lower() for h in allowed_hosts))
    if not api_key:
        raise ValueError("an API key is required")
    if not model:
        raise ValueError("a model name is required")
    if session_header and not valid_session_header(session_header):
        raise ValueError("the session header name must be 1 to 64 letters, digits or hyphens")
    session_id = f"rm-{uuid.uuid4().hex}" if session_header else ""
    secrets = (api_key, session_id)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def call(prompt: str) -> str:
        body = json.dumps({"model": model, "max_tokens": max_tokens,
                           "messages": [{"role": "user", "content": prompt}]}, ensure_ascii=False).encode("utf-8")
        headers = {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION,
                   "content-type": "application/json", "user-agent": user_agent}
        if session_header:
            headers[session_header] = session_id
        request = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with opener.open(request, timeout=timeout) as reply:
                raw = reply.read(MAX_REPLY_BYTES + 1)
        except urllib.error.HTTPError as exc:
            try:
                payload = exc.read(MAX_REPLY_BYTES)
            except OSError:
                payload = b""
            finally:
                exc.close()
            raise _http_error(exc.code, payload, secrets) from None
        except (OSError, http.client.HTTPException):  # URLError, timeouts and resets are OSError subclasses
            raise RuntimeError("cannot reach the model provider") from None
        if len(raw) > MAX_REPLY_BYTES:
            raise RuntimeError("the model provider's reply is larger than 1 MiB")
        return _reply_text(raw)

    return call


def parse_json(text: str) -> dict[str, Any]:
    """Pull the first JSON object out of a model reply; raise ValueError if none."""
    found = re.search(r"\{.*\}", text, re.S)
    if not found:
        raise ValueError(f"no JSON in reply: {text[:200]}")
    result: dict[str, Any] = json.loads(found.group(0))
    return result
