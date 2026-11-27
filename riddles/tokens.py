"""Scoped bearer tokens for the REST API and the MCP server.

Gotchas:
- Only a SHA-256 hash is stored, in `tokens.json` (owner-only) next to the database. The token itself
  is shown once, at creation. A lost token is replaced, never recovered.
- A video thread gets `VIDEO_THREAD_SCOPES` (read and episodes:write). Never give it `answers:read`.
- `issue_ephemeral` makes a token that lives in memory only. `riddles serve` uses it for the UI login, in local
  mode only (never with RIDDLES_PUBLIC_HOSTS set), and the API refuses it on requests that came through the edge.
- `RateLimiter` is a sliding window per key, in memory only. It holds keys (token names, addresses), never tokens.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import stat
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .models import ALL_SCOPES, Invalid, NotFound, Principal, with_scopes

PREFIX = "rm_"
MAX_KEYS = 10_000


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class RateLimiter:
    """At most `limit` hits per key in any `window_seconds`. Thread-safe.

    Memory is bounded: a key with no hits left in the window is dropped, and at most MAX_KEYS keys are
    tracked. When the cap is reached the least recently used key goes first.
    """

    def __init__(self, limit: int, window_seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        if limit < 1 or window_seconds <= 0:
            raise ValueError("limit must be at least 1 and the window must be positive")
        self.limit = limit
        self.window = window_seconds
        self._clock = clock
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        """Record a hit and return True, or return False when the key is at its limit."""
        with self._lock:
            now = self._clock()
            hits = self._prune(key, now)
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            self._hits[key] = hits  # re-inserts a key that was dropped as empty
            self._hits.move_to_end(key)
            if len(self._hits) > MAX_KEYS:
                self._hits.popitem(last=False)
            return True

    def retry_after(self, key: str) -> int:
        """Whole seconds until the key has room again, 0 if it has room now."""
        with self._lock:
            now = self._clock()
            hits = self._prune(key, now)
            if len(hits) < self.limit:
                return 0
            return max(1, math.ceil(hits[0] + self.window - now))

    def _prune(self, key: str, now: float) -> deque[float]:
        """The key's hits still inside the window. Drops the key when none are left."""
        hits = self._hits.get(key)
        if hits is None:
            return deque()
        while hits and now - hits[0] >= self.window:
            hits.popleft()
        if not hits:
            del self._hits[key]
            return deque()
        self._hits.move_to_end(key)
        return hits


class TokenStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._ephemeral: dict[str, Principal] = {}

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        items = data.get("tokens", [])
        return items if isinstance(items, list) else []

    def _save(self, items: list[dict[str, Any]]) -> None:
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"tokens": items}, fh, indent=2)
        tmp.replace(self.path)

    def create(self, name: str, scopes: tuple[str, ...]) -> tuple[str, str]:
        """Return (token, id). The token is not stored and cannot be shown again."""
        if not name.strip():
            raise Invalid("token name is required")
        with_scopes(name, scopes)  # validates the scope names
        token = PREFIX + secrets.token_urlsafe(32)
        items = self._load()
        entry_id = secrets.token_hex(4)
        items.append({"id": entry_id, "name": name.strip(), "scopes": list(scopes), "hash": _hash(token),
                      "created_at": datetime.now(UTC).isoformat(timespec="seconds"), "revoked": False})
        self._save(items)
        return token, entry_id

    def verify(self, token: str, *, allow_ephemeral: bool = True) -> Principal | None:
        """The principal for a token, or None. `allow_ephemeral=False` ignores in-memory tokens (the UI login),
        so a request that did not come straight to the local listener cannot use one."""
        if not token:
            return None
        wanted = _hash(token)
        if allow_ephemeral:
            for known, principal in self._ephemeral.items():
                if hmac.compare_digest(known, wanted):
                    return principal
        for item in self._load():
            if not item.get("revoked") and hmac.compare_digest(str(item.get("hash", "")), wanted):
                return with_scopes(str(item["name"]), tuple(str(s) for s in item["scopes"]))
        return None

    def list_tokens(self) -> list[dict[str, Any]]:
        """Token metadata only. Hashes are not returned."""
        return [{k: v for k, v in item.items() if k != "hash"} for item in self._load()]

    def revoke(self, entry_id: str) -> None:
        items = self._load()
        for item in items:
            if item["id"] == entry_id:
                item["revoked"] = True
                self._save(items)
                return
        raise NotFound(f"token {entry_id} not found")

    def issue_ephemeral(self, name: str, scopes: tuple[str, ...] = ALL_SCOPES) -> str:
        token = PREFIX + secrets.token_urlsafe(32)
        self._ephemeral[_hash(token)] = with_scopes(name, scopes)
        return token
