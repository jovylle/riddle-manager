"""Constants, scopes and errors for the Riddle Manager. No logic and no I/O.

Gotchas:
- `answer` and `aliases` are private. Only core.py decides who sees them, through Principal.can().
- Scopes: riddles:read, riddles:write, answers:read, ai:use, episodes:write. A video thread token
  gets riddles:read and episodes:write only.
"""
from __future__ import annotations

from dataclasses import dataclass

LANGUAGES = ("tl", "en")
STATUSES = ("draft", "approved", "in_production", "used", "retired")
SOURCES = ("user", "ai", "import")

SCOPE_READ = "riddles:read"
SCOPE_WRITE = "riddles:write"
SCOPE_ANSWERS = "answers:read"
SCOPE_AI = "ai:use"
SCOPE_EPISODES = "episodes:write"
ALL_SCOPES = (SCOPE_READ, SCOPE_WRITE, SCOPE_ANSWERS, SCOPE_AI, SCOPE_EPISODES)
VIDEO_THREAD_SCOPES = (SCOPE_READ, SCOPE_EPISODES)

CAST_BASE_FIELDS = ("line", "loc", "pal", "victim", "vshort", "teller", "tshort", "mouth", "voice", "view")
CAST_FIELDS = (*CAST_BASE_FIELDS, "accent", "lang")  # accent and lang exist only in the English series
RIDDLE_EDITABLE = ("language", "text", "answer", "difficulty", "theme", "status", "notes")


class RiddleError(Exception):
    """Base class. `code` maps to an HTTP status in api.py."""
    code = 400


class NotFound(RiddleError):
    code = 404


class Forbidden(RiddleError):
    code = 403


class Invalid(RiddleError):
    code = 422


class Conflict(RiddleError):
    code = 409


@dataclass(frozen=True)
class Principal:
    """Who is calling. `name` is for the audit trail; `scopes` decide what is visible."""
    name: str
    scopes: frozenset[str]

    def can(self, scope: str) -> bool:
        return scope in self.scopes

    def require(self, scope: str) -> None:
        if scope not in self.scopes:
            raise Forbidden(f"missing scope {scope}")


def admin(name: str = "admin") -> Principal:
    return Principal(name, frozenset(ALL_SCOPES))


def with_scopes(name: str, scopes: tuple[str, ...]) -> Principal:
    unknown = set(scopes) - set(ALL_SCOPES)
    if unknown:
        raise Invalid(f"unknown scope(s): {', '.join(sorted(unknown))}")
    return Principal(name, frozenset(scopes))
