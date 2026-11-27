"""Scoped bearer tokens for the REST API and the MCP server.

Gotchas:
- Only a SHA-256 hash is stored, in `tokens.json` (owner-only) next to the database. The token itself
  is shown once, at creation. A lost token is replaced, never recovered.
- A video thread gets `VIDEO_THREAD_SCOPES` (read and episodes:write). Never give it `answers:read`.
- `issue_ephemeral` makes a token that lives in memory only. `riddles serve` uses it for the UI login.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .models import ALL_SCOPES, Invalid, NotFound, Principal, with_scopes

PREFIX = "rm_"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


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

    def verify(self, token: str) -> Principal | None:
        if not token:
            return None
        wanted = _hash(token)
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
