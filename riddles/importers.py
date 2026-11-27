"""Read the source files and load them into the database. Nothing here writes to the source folders.

Gotchas:
- Idempotent: running twice changes nothing and creates no versions. Empty fields are filled. A non-empty field
  is never overwritten; a different value is counted as a conflict and left alone.
- Reports hold counts, riddle codes and warning strings ("CODE: reason" or "row N: reason"). Never riddle text
  or answers. Tests check this.
- Episode folders: only `NN` and `NN-tl` are episodes; other folders are listed as skipped. From episode.json only
  `flow_user` is read. The other fields may hold answers and are never copied.
- A riddle created by the import is 'approved' when an episode folder matches its code, else 'draft'.
- cast-e also has accent and lang; they are stored like the other cast fields.
- Keep HEADER and SEPARATOR in step with exporters.py (importers may not import exporters).
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import leak
from .core import CODE_RE, Core, Row
from .models import CAST_FIELDS, SCOPE_ANSWERS, SCOPE_EPISODES, SCOPE_WRITE, Invalid, NotFound, Principal

Report = dict[str, Any]

TABLE_HEADER_RE = re.compile(r"^\|\s*Episode\s*\|\s*Riddle\s*\|\s*Answer\s*\|$")
SEPARATOR_RE = re.compile(r"^\|(\s*:?-{3,}:?\s*\|)+$")
UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")
EPISODE_FOLDER_RE = re.compile(r"(\d+)(-tl)?")
PREAMBLE_META = "answers_md_preamble"
FOOTER_META = "answers_md_footer"
TAGALOG_WORDS = frozenset(
    "ang ng sa na ako ikaw ay mga hindi at ko mo niya ito may wala".split()
)
TAGALOG_MIN_HITS = 2
TAGALOG_MIN_SHARE = 0.2


@dataclass(frozen=True)
class AnswerRow:
    number: int  # 1-based data row, for warnings
    code: str
    text: str
    answer: str


@dataclass(frozen=True)
class AnswersFile:
    preamble: str  # everything before the table header, kept so export can reproduce the file
    footer: str  # everything after the table
    table_rows: int
    rows: list[AnswerRow]
    warnings: list[str]


def guess_language(code: str, text: str) -> str:
    """'tl' for T-prefixed codes and '-tl' suffixes. Otherwise a Tagalog stop-word count decides."""
    if code.upper().startswith("T") or code.lower().endswith("-tl"):
        return "tl"
    words = re.findall(r"[a-z]+", text.lower())
    if not words:
        return "en"
    hits = sum(1 for word in words if word in TAGALOG_WORDS)
    return "tl" if hits >= TAGALOG_MIN_HITS and hits / len(words) >= TAGALOG_MIN_SHARE else "en"


def _cells(line: str) -> list[str]:
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|") and not body.endswith("\\|"):
        body = body[:-1]
    return [part.strip().replace("\\|", "|") for part in UNESCAPED_PIPE.split(body)]


def parse_answers_md(content: str) -> AnswersFile:
    """Parse the pipe table. Rows that cannot be used are skipped and reported by row number."""
    lines = content.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if TABLE_HEADER_RE.match(line.strip())), None)
    if start is None:
        raise Invalid("answers.md has no 'Episode | Riddle | Answer' table header")
    body = start + 1
    if body < len(lines) and SEPARATOR_RE.match(lines[body].strip()):
        body += 1
    end = body
    while end < len(lines) and lines[end].lstrip().startswith("|"):
        end += 1
    rows: list[AnswerRow] = []
    warnings: list[str] = []
    seen: set[str] = set()
    table = lines[body:end]
    for number, line in enumerate(table, start=1):
        cells = _cells(line)
        if len(cells) != 3:
            warnings.append(f"row {number}: expected 3 cells")
            continue
        code = cells[0].replace(" ", "")
        if not CODE_RE.fullmatch(code):
            warnings.append(f"row {number}: invalid code")
            continue
        if code in seen:
            warnings.append(f"row {number}: duplicate code, skipped")
            continue
        if not cells[1]:
            warnings.append(f"row {number}: empty riddle text, skipped")
            continue
        seen.add(code)
        rows.append(AnswerRow(number, code, cells[1], cells[2]))
    return AnswersFile(preamble="".join(lines[:start]), footer="".join(lines[end:]), table_rows=len(table),
                       rows=rows, warnings=warnings)


def _report() -> Report:
    return {"created": 0, "updated": 0, "unchanged": 0, "conflicts": 0, "conflict_codes": [], "warnings": [],
            "rows": 0, "episodes_recorded": 0, "episodes_unchanged": 0, "unmatched_folders": [],
            "skipped_folders": []}


def _merge(reports: Iterable[Report]) -> Report:
    total = _report()
    for report in reports:
        for key, value in report.items():
            if isinstance(value, list):
                total.setdefault(key, []).extend(value)
            else:
                total[key] = total.get(key, 0) + value
    return total


def _same(a: str, b: str) -> bool:
    return leak.normalise(a)[0] == leak.normalise(b)[0]


def _lookup(core: Core, who: Principal, code: str) -> Row | None:
    try:
        return core.get_riddle(who, code, include_deleted=True)
    except NotFound:
        return None


def _codes(core: Core, who: Principal) -> set[str]:
    """Codes of live riddles in the database."""
    codes: set[str] = set()
    offset = 0
    while True:
        page = core.list_riddles(who, limit=500, offset=offset)
        items = page["items"]
        codes.update(str(item["code"]) for item in items)
        offset += len(items)
        if not items or offset >= int(page["total"]):
            return codes


def _store_meta(core: Core, key: str, value: str, report: Report) -> None:
    current = core.get_meta(key)
    if current == value:
        return
    if current:
        report["conflicts"] += 1
        report["warnings"].append(f"{key} differs from the stored value; the stored value is kept")
        return
    core.set_meta(key, value)


def _apply_riddle(core: Core, who: Principal, code: str, existing: Row, wanted: dict[str, str],
                  report: Report) -> None:
    fill: dict[str, str] = {}
    conflict = False
    for name, value in wanted.items():
        if not value:
            continue
        current = str(existing.get(name) or "")
        if not current:
            fill[name] = value
        elif not _same(current, value):
            conflict = True
    if conflict:
        report["conflicts"] += 1
        report["conflict_codes"].append(code)
    if fill:
        core.update_riddle(who, code, fill, reason="import", strict=False)
        report["updated"] += 1
    elif not conflict:
        report["unchanged"] += 1


def _match_folders(names: Iterable[str], codes: set[str]) -> tuple[dict[str, str | None], list[str]]:
    """Episode folder -> riddle code (None if no code matches). Returns (matches, skipped non-episode folders)."""
    matches: dict[str, str | None] = {}
    skipped: list[str] = []
    numeric = {code: int(code) for code in codes if code.isdigit()}
    for name in sorted(names):
        found = EPISODE_FOLDER_RE.fullmatch(name)
        if found is None:
            skipped.append(name)
            continue
        number = int(found.group(1))
        if found.group(2):
            target = f"T{number:02d}"
            matches[name] = target if target in codes else None
            continue
        same_number = [code for code, value in numeric.items() if value == number]
        if name in same_number:
            matches[name] = name
        elif len(same_number) == 1:
            matches[name] = same_number[0]
        else:
            matches[name] = None
    return matches, skipped


def import_answers_md(core: Core, who: Principal, path: Path, *, approved: frozenset[str] = frozenset()) -> Report:
    """Load riddles and answers from answers.md. `approved` lists codes that get status 'approved' when created."""
    who.require(SCOPE_WRITE)
    who.require(SCOPE_ANSWERS)
    parsed = parse_answers_md(path.read_text(encoding="utf-8"))
    report = _report()
    report["rows"] = parsed.table_rows
    report["warnings"].extend(parsed.warnings)
    _store_meta(core, PREAMBLE_META, parsed.preamble, report)
    _store_meta(core, FOOTER_META, parsed.footer, report)
    for row in parsed.rows:
        existing = _lookup(core, who, row.code)
        if existing is None:
            core.create_riddle(who, language=guess_language(row.code, row.text), text=row.text, code=row.code,
                               answer=row.answer, status="approved" if row.code in approved else "draft",
                               source="import", reason="import", strict=False)
            report["created"] += 1
        elif existing["deleted"]:
            report["warnings"].append(f"{row.code}: deleted riddle, not imported")
        else:
            _apply_riddle(core, who, row.code, existing, {"text": row.text, "answer": row.answer}, report)
    return report


def _cast_entries(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    cast = data.get("cast", {}) if isinstance(data, dict) else {}
    return cast if isinstance(cast, dict) else {}


def import_cast_json(core: Core, who: Principal, path: Path, series: str, *,
                     approved: frozenset[str] = frozenset()) -> Report:
    """Load one cast file ('t' or 'e'). A cast key without a riddle creates a draft with the cast line as text."""
    who.require(SCOPE_WRITE)
    if series not in ("t", "e"):
        raise Invalid("series must be 't' or 'e'")
    data = json.loads(path.read_text(encoding="utf-8"))
    report = _report()
    _store_meta(core, f"cast_style_{series}", str(data.get("style", "")), report)
    language = "tl" if series == "t" else "en"
    ignored: set[str] = set()
    for key, entry in _cast_entries(path).items():
        code = str(key).upper()
        if not CODE_RE.fullmatch(code) or not isinstance(entry, dict):
            report["warnings"].append(f"{key}: invalid cast entry, skipped")
            continue
        ignored.update(str(name) for name in entry if name not in CAST_FIELDS)
        values = {name: str(entry[name]) for name in CAST_FIELDS if entry.get(name) is not None}
        existing = _lookup(core, who, code)
        if existing is None:
            if not values.get("line", "").strip():
                report["warnings"].append(f"{code}: no cast line, not created")
                continue
            core.create_riddle(who, language=language, text=values["line"], code=code,
                               status="approved" if code in approved else "draft", source="import", reason="import",
                               strict=False)
            core.set_cast(who, code, values, strict=False)
            report["created"] += 1
            continue
        if existing["deleted"]:
            report["warnings"].append(f"{code}: deleted riddle, cast not imported")
            continue
        current = core.get_cast(who, code)
        fill: dict[str, str] = {}
        conflict = False
        for name, value in values.items():
            if not value:
                continue
            present = str(current.get(name) or "")
            if not present:
                fill[name] = value
            elif present != value:
                conflict = True
        if conflict:
            report["conflicts"] += 1
            report["conflict_codes"].append(code)
        if fill:
            core.set_cast(who, code, fill, strict=False)
            report["updated"] += 1
        elif not conflict:
            report["unchanged"] += 1
    if ignored:
        report["warnings"].append(f"cast {series}: fields not stored: {', '.join(sorted(ignored))}")
    return report


def _flow_account(folder: Path, report: Report, name: str) -> str:
    meta = folder / "episode.json"
    if not meta.is_file():
        return ""
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        report["warnings"].append(f"{name}: episode.json unreadable, flow account not set")
        return ""
    value = data.get("flow_user") if isinstance(data, dict) else None
    return "" if value is None else str(value)


def import_episodes(core: Core, who: Principal, episodes_dir: Path) -> Report:
    """Record one episode per matching folder. Only the folder name, path, language and flow account are stored."""
    who.require(SCOPE_EPISODES)
    report = _report()
    folders = [p.name for p in episodes_dir.iterdir() if p.is_dir()]
    matches, skipped = _match_folders(folders, _codes(core, who))
    report["skipped_folders"].extend(skipped)
    for name in sorted(matches):
        code = matches[name]
        if code is None:
            report["unmatched_folders"].append(name)
            continue
        folder = episodes_dir / name
        wanted = {
            "project_slug": name,
            "language": "tl" if name.endswith("-tl") else "",
            "folder_path": str(folder.resolve()),
            "flow_account": _flow_account(folder, report, name),
        }
        riddle = core.get_riddle(who, code)
        current = next((e for e in core.episodes(who, code) if str(e["number"]) == name), {})
        fill: dict[str, str] = {}
        conflict = False
        for field_name, value in wanted.items():
            if not value:
                continue
            present = str(current.get(field_name) or "")
            if not present:
                fill[field_name] = value
            elif present != value:
                conflict = True
        if conflict:
            report["conflicts"] += 1
            report["conflict_codes"].append(str(riddle["code"]))
        if fill:
            core.record_episode(who, code, name, **fill)
            report["episodes_recorded"] += 1
        else:
            report["episodes_unchanged"] += 1
    return report


def import_all(core: Core, who: Principal, videos_dir: Path, cast_dir: Path) -> Report:
    """Answers, both cast files and episode folders, in one report. Source files are read only."""
    answers_path = videos_dir / "answers.md"
    episodes_dir = videos_dir / "episodes"
    casts = [("t", cast_dir / "cast-t-series.json"), ("e", cast_dir / "cast-e-series.json")]
    warnings: list[str] = []
    file_codes: set[str] = set()
    if answers_path.is_file():
        file_codes.update(r.code for r in parse_answers_md(answers_path.read_text(encoding="utf-8")).rows)
    for _series, path in casts:
        if path.is_file():
            file_codes.update(str(key).upper() for key in _cast_entries(path))
    folders = [p.name for p in episodes_dir.iterdir() if p.is_dir()] if episodes_dir.is_dir() else []
    matches, _skipped = _match_folders(folders, _codes(core, who) | file_codes)
    approved = frozenset(code for code in matches.values() if code)
    reports: list[Report] = []
    if answers_path.is_file():
        reports.append(import_answers_md(core, who, answers_path, approved=approved))
    else:
        warnings.append(f"answers.md not found in {videos_dir}")
    for series, path in casts:
        if path.is_file():
            reports.append(import_cast_json(core, who, path, series, approved=approved))
        else:
            warnings.append(f"cast-{series}-series.json not found in {cast_dir}")
    if episodes_dir.is_dir():
        reports.append(import_episodes(core, who, episodes_dir))
    else:
        warnings.append(f"episodes folder not found in {videos_dir}")
    reports.append({"warnings": warnings})
    return _merge(reports)


def verify_against(core: Core, who: Principal, answers_md: Path) -> dict[str, int]:
    """Compare answers.md with the database. Counts only, nothing is echoed back."""
    who.require(SCOPE_ANSWERS)
    parsed = parse_answers_md(answers_md.read_text(encoding="utf-8"))
    counts = {"rows": parsed.table_rows, "matched": 0, "mismatched": 0, "missing_in_db": 0,
              "skipped": parsed.table_rows - len(parsed.rows)}
    for row in parsed.rows:
        existing = _lookup(core, who, row.code)
        if existing is None or existing["deleted"]:
            counts["missing_in_db"] += 1
            continue
        same = _same(str(existing["text"]), row.text) and _same(str(existing["answer"]), row.answer)
        counts["matched" if same else "mismatched"] += 1
    return counts
