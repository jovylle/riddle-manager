"""Write answers.md and cast JSON from the database. Nothing here touches the disk; the CLI decides where files go.

Gotchas:
- export_answers_md needs answers:read. It reproduces the file the importer read: stored preamble, the canonical
  header, one row per live riddle that has an answer (ordered by id), then the stored footer.
- A '|' inside a cell is written as '\\|' and unescaped on import. A line break inside a cell becomes a space,
  so a multi-line riddle does not round-trip byte for byte.
- export_cast_json reads through Core.get_cast, so values are redacted for principals without answers:read.
  accent and lang (cast-e only) are exported only when set.
"""
from __future__ import annotations

from typing import Any

from .core import Core, Row
from .models import CAST_BASE_FIELDS, CAST_FIELDS, SCOPE_ANSWERS, Invalid, Principal

HEADER = "| Episode | Riddle | Answer |"
SEPARATOR = "|---|---|---|"
PAGE = 500
CAST_PREFIX = {"t": "T", "e": "E"}


def _cell(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()


def _live_riddles(core: Core, who: Principal) -> list[Row]:
    items: list[Row] = []
    offset = 0
    while True:
        page = core.list_riddles(who, limit=PAGE, offset=offset)
        batch = page["items"]
        items.extend(batch)
        offset += len(batch)
        if not batch or offset >= int(page["total"]):
            return items


def export_answers_md(core: Core, who: Principal) -> str:
    who.require(SCOPE_ANSWERS)
    rows = sorted((r for r in _live_riddles(core, who) if r.get("answer")), key=lambda r: int(r["id"]))
    lines = [f"| {_cell(str(r['code']))} | {_cell(str(r['text']))} | {_cell(str(r['answer']))} |\n" for r in rows]
    return "".join([core.get_meta("answers_md_preamble"), HEADER + "\n", SEPARATOR + "\n", *lines,
                    core.get_meta("answers_md_footer")])


def export_cast_json(core: Core, who: Principal, series: str) -> dict[str, Any]:
    """{style, cast: {lowercase code: {line, loc, ...}}} for one series, in the shape of the original cast files."""
    if series not in CAST_PREFIX:
        raise Invalid("series must be 't' or 'e'")
    prefix = CAST_PREFIX[series]
    cast: dict[str, dict[str, str]] = {}
    for riddle in sorted(_live_riddles(core, who), key=lambda r: str(r["code"])):
        code = str(riddle["code"])
        if not code.upper().startswith(prefix):
            continue
        entry = core.get_cast(who, code)
        cast[code.lower()] = {field: str(entry.get(field, "")) for field in CAST_FIELDS
                              if field in CAST_BASE_FIELDS or entry.get(field)}
    return {"style": core.get_meta(f"cast_style_{series}"), "cast": cast}
