"""Every operation on riddles. REST, MCP, CLI and chat all call this and nothing else touches the database.

Gotchas:
- Answer safety lives here. A Principal without `answers:read` never receives `answer` or `aliases`,
  and free-text fields (notes, theme, tags, wrong guesses, cast values, episodes) are hidden against them.
- Probing rule for a caller without `answers:read` (docs/decisions/0005-online-server.md, "Probing"):
  (A) text is never shown partly hidden. A stored field that names any riddle's answer, alias or old answer (by
  substring) comes back whole as MESSAGE_HIDDEN, never with '[hidden]' marks that show where a word matched
  (`_hide`). (B) every text such a caller writes (riddle fields, tags, reasons, cast, wrong guesses, proposals,
  episode fields, chat messages) is charged to the per-principal hourly WORD budget through `_spend_probe_budget`
  BEFORE it is stored or compared, success or failure. (C) what the caller sees about its own text depends on the
  secrets only through that placeholder, and each such bit was paid for by (B). Callers with answers:read are exempt.
- `check_text` gives a caller without `answers:read` a yes or no and a fixed message, nothing else.
- A caller without `answers:read` cannot use `tag=`, `q=` or `find_duplicates` to look inside a riddle whose stored
  text, theme, notes or tags contain ANY riddle's answer or alias: those riddles are left out of the matching.
- Chat sessions belong to the principal that opened them. A row (message, reply, tool row, session title) of a
  principal without `answers:read` is hidden or shown ONCE, when it is written, and stored that way (`decided`);
  reading does not compare it with the terms again, so a word added later cannot be tested by polling. Only rows
  from before that column existed are still compared on every read.
- Versions store the answer too. They follow the same visibility rule as the riddle.
- The terms (`_every_secret_term`) are decrypted once and kept on the Core until a write that can change them
  (`_tx`) or a re-key. Terms from change proposals count for a caller with answers:read and for a model prompt only:
  for everyone else a proposal counts once it is accepted, because by then it is the riddle's answer or alias. A
  caller without answers:read may set at most MAX_ALIASES aliases at once and have MAX_OPEN_PROPOSALS open proposals.
- The cache is checked on every read against SQLite's `PRAGMA data_version`, which changes when ANOTHER connection
  (the CLI, a second process) commits, so a write made outside this Core is noticed. If that check fails the cache
  counts as empty. The needle cache in `leak` is dropped with it.
- Stored free text of a caller without answers:read (riddle fields, tags, cast, wrong guesses, proposals, episodes) is
  re-checked on every read, so a word list built from it would test every answer added later. It is therefore bounded
  for life per principal name: STORED_UNITS_CAP stored units, MAX_TERMS_PER_PRINCIPAL answers and aliases added,
  MAX_TAGS tags per riddle and MAX_CREATES_PER_DAY riddles per day (`_charge_stored`, `reset_quota`). A term
  shorter than leak.MIN_TERM is refused.
- Reads of the answer by the AI layer use `_secret_terms`, which is private to this module. The AI layer
  gets only redacted text back from `redact_for_model`, never the terms.
"""
from __future__ import annotations

import difflib
import json
import re
import sqlite3
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import leak
from .models import (
    CAST_FIELDS,
    LANGUAGES,
    RIDDLE_EDITABLE,
    SCOPE_AI,
    SCOPE_ANSWERS,
    SCOPE_EPISODES,
    SCOPE_READ,
    SCOPE_WRITE,
    SOURCES,
    STATUSES,
    Conflict,
    Forbidden,
    Invalid,
    NotFound,
    Principal,
)
from .vault import Vault, is_sealed

Row = dict[str, Any]
Ref = int | str

CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
MAX_SPOKEN_SECONDS = 7.0
WORDS_PER_SECOND = 2.4
DUPLICATE_RATIO = 0.8
WORD_BUDGET_PER_HOUR = 200  # word-units per principal name per hour
CHARS_PER_UNIT = 6  # one unit buys a word of this many characters; a longer word costs more, so gluing saves nothing
MAX_CHECK_CHARS = 600
MAX_CHAT_CHARS = 2000
NOT_ACCEPTED = "that text was not accepted; reword it"
RATE_LIMITED = "leak-check rate limit reached; try again later"
CHECK_MESSAGE = "checked; the result is yes or no only"
MESSAGE_HIDDEN = "[message hidden: it contained protected text]"
MAX_ALIASES = 10  # aliases in one proposal (or one riddle written by a caller without answers:read)
MAX_OPEN_PROPOSALS = 20  # open change proposals per principal name
MAX_TAGS = 10  # tags on one riddle written by a caller without answers:read
STORED_UNITS_CAP = 2000  # lifetime units of stored free text per principal name without answers:read
MAX_TERMS_PER_PRINCIPAL = 50  # lifetime answers and aliases a principal name without answers:read may add
MAX_CREATES_PER_DAY = 20  # riddles one principal name without answers:read may create in 24 hours
# Edits to these fields are compared with the stored answer, so they spend the probe budget.
COMPARED_FIELDS = frozenset({"text", "theme", "notes", "tags", "answer", "aliases"})
BANNED_IMAGERY = ("gore", "decapitat", "noose", "hanging", "hanged", "suicide", "dismember", "entrails")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Core:
    def __init__(self, conn: sqlite3.Connection, vault: Vault | None = None) -> None:
        self.conn = conn
        self._lock = threading.RLock()
        self._depth = 0
        # The decrypted, normalised term lists are kept until a write that can change them (`_tx`) bumps the version.
        self._terms_version = 0
        self._terms_dirty = False
        self._terms_cache: tuple[int, int | None, list[str], list[str]] | None = None
        self._vault: Vault | None = None
        stored = self.vault_header()
        if stored is not None:
            if vault is None:
                raise Forbidden("the database is encrypted; unlock it with the passphrase")
            if vault.header.get("salt") != stored.get("salt"):
                raise Forbidden("this passphrase belongs to a different vault")
            self._vault = vault

    # ---- plumbing -------------------------------------------------------------------------

    @contextmanager
    def _tx(self, terms_change: bool = True) -> Iterator[None]:
        """One transaction. `terms_change` is False only for writes that cannot alter an answer, an alias, a version or
        a proposal (the probe budget, chat rows, the AI log); every other write drops the cached term lists."""
        with self._lock:
            if self._depth:  # nested: the outer transaction commits or rolls back everything
                self._terms_dirty = self._terms_dirty or terms_change
                yield
                return
            self.conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            self._terms_dirty = terms_change
            try:
                yield
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")
            finally:
                self._depth = 0
                if self._terms_dirty:
                    self._terms_dirty = False
                    self._terms_version += 1

    def _data_version(self) -> int | None:
        """SQLite's `data_version`: it changes when another connection commits. None if it cannot be read."""
        try:
            with self._lock:
                row = self.conn.execute("PRAGMA data_version").fetchone()
            return int(row[0])
        except (sqlite3.Error, TypeError, ValueError, IndexError):
            return None

    def _one(self, sql: str, args: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            row: sqlite3.Row | None = self.conn.execute(sql, args).fetchone()
        return row

    def _all(self, sql: str, args: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            rows: list[sqlite3.Row] = self.conn.execute(sql, args).fetchall()
        return rows

    @staticmethod
    def read_vault_header(conn: sqlite3.Connection) -> dict[str, Any] | None:
        """The stored vault header if answer encryption is on, else None. Readable without the passphrase."""
        row = conn.execute("SELECT value FROM meta WHERE key = 'vault'").fetchone()
        if row is None:
            return None
        header: dict[str, Any] = json.loads(row["value"])
        return header

    def vault_header(self) -> dict[str, Any] | None:
        with self._lock:
            return self.read_vault_header(self.conn)

    def _seal(self, value: str) -> str:
        return self._vault.seal(value) if self._vault else value

    def _unseal(self, value: str) -> str:
        if not is_sealed(value):
            return value
        if self._vault is None:
            raise Forbidden("the database is encrypted; unlock it with the passphrase")
        return self._vault.open(value)

    def _row(self, ref: Ref, include_deleted: bool = False) -> sqlite3.Row:
        column = "id" if isinstance(ref, int) else "code"
        row = self._one(f"SELECT * FROM riddle WHERE {column} = ?", (ref,))
        if row is None or (row["deleted"] and not include_deleted):
            raise NotFound(f"riddle {ref} not found")
        return row

    def _secret_terms(self, riddle_id: int) -> list[str]:
        """The answer and its aliases. Private: callers use them to check or redact, never to return."""
        row = self._one("SELECT answer FROM riddle WHERE id = ?", (riddle_id,))
        terms = [self._unseal(row["answer"])] if row and row["answer"] else []
        rows = self._all("SELECT alias FROM riddle_alias WHERE riddle_id = ?", (riddle_id,))
        return terms + [self._unseal(r["alias"]) for r in rows]

    def _hidden_terms(self, who: Principal) -> list[str]:
        """What to hide from `who`: every answer, alias and old answer (see `_every_secret_term`), or nothing for a
        caller with answers:read. A public method calls this once and passes the list down."""
        return [] if who.can(SCOPE_ANSWERS) else self._every_secret_term()

    @staticmethod
    def _hide(terms: list[str], value: str) -> str:
        """`value` as a caller without answers:read may see it: whole, or MESSAGE_HIDDEN if any term hits it, by
        substring ('05<answer>' is hidden too). Never the text with marks in it: a mark shows where a word matched,
        and the caller may have written the text. `terms` is empty for a caller with answers:read, which leaves the
        value as it is."""
        return MESSAGE_HIDDEN if value and terms and leak.find_hits(value, terms) else value

    def _refuse_answer_in(self, descriptive: bool, terms: list[str], /, **fields: str | Sequence[str]) -> None:
        """Raise if any field names the answer or an alias. The message never holds the term.

        `descriptive` is True for a caller who may read answers, or when `terms` came from the caller itself. Any
        other caller gets one fixed message that does not say why, so the refusal is not a signal about the answer.
        """
        for name, value in fields.items():
            for item in ([value] if isinstance(value, str) else value):
                if item and leak.find_word_hits(item, terms):
                    raise Conflict(f"{name} names the answer; reword it" if descriptive else NOT_ACCEPTED)

    @staticmethod
    def _strings(values: Iterable[Any]) -> list[str]:
        """The strings in `values`, one level of lists flattened. Anything else is ignored."""
        out: list[str] = []
        for v in values:
            if isinstance(v, str):
                out.append(v)
            elif isinstance(v, (list, tuple)):
                out += [str(x) for x in v]
        return out

    @staticmethod
    def _units(texts: Iterable[str]) -> int:
        """What a call costs: the larger of two prices, and never less than 1. One is the distinct normalised words in
        `texts`, one unit per CHARS_PER_UNIT characters of each (at least one unit per word). The other is the
        length of all the normalised text at the same rate, because a term matches across separators: letters
        joined by spaces, hyphens or zero-width characters must not cost less than the same letters glued. A text given
        twice (an edit's note and reason) is priced once."""
        items = list(texts)
        distinct = {w for t in items for w in leak.words(t)}
        by_word = sum(-(-len(w) // CHARS_PER_UNIT) for w in distinct)
        by_length = -(-sum(len(leak.normalise(t)[0]) for t in set(items)) // CHARS_PER_UNIT)
        return max(1, by_word, by_length)

    def _spend_probe_budget(self, who: Principal, kind: str, texts: Iterable[str] = (), *,
                            riddle_id: int | None = None, target: str = "",
                            max_chars: int = MAX_CHECK_CHARS) -> int | None:
        """Charge `who`'s hourly word budget BEFORE caller text is compared with an answer.

        Every path that compares caller text with a stored answer calls this first, so success and failure cost the
        same and a token without answers:read cannot bisect the answer. One call tests as many guesses as it has
        words, so the price is the number of distinct words (`_units`), not one per call. `check_text` shares the
        budget through the leak_check table. The charge is committed on its own, so a later failure does not undo
        it. A caller with answers:read is exempt and gets None. Otherwise returns the id of the leak_check row.
        Raises Invalid when a text is longer than `max_chars` (before anything is charged or compared) and Forbidden
        when the call costs more than what is left; then nothing is compared and at most what was left is charged.
        """
        if who.can(SCOPE_ANSWERS):
            return None
        items = list(texts)
        if any(len(t) > max_chars for t in items):
            raise Invalid(f"text is too long (limit {max_chars} characters)")
        cost = self._units(items)
        with self._tx(terms_change=False):
            since = (datetime.now(UTC) - timedelta(hours=1)).isoformat(timespec="seconds")
            used = self._one("SELECT COALESCE(SUM(units), 0) AS n FROM leak_check"
                             " WHERE checked_by = ? AND created_at >= ?", (who.name, since))
            left = max(0, WORD_BUDGET_PER_HOUR - (int(used["n"]) if used is not None else 0))
            entry = 0
            if left:
                cur = self.conn.execute(
                    "INSERT INTO leak_check (riddle_id, target, ok, hit_count, checked_by, created_at, units)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (riddle_id, target or f"probe:{kind}", 1, 0, who.name, _now(), min(cost, left)))
                entry = int(cur.lastrowid or 0)
        if cost > left:
            raise Forbidden(RATE_LIMITED)
        return entry

    def _names_any_answer(self, row: sqlite3.Row, terms: list[str]) -> bool:
        """True if the stored line, theme, notes or a tag of this riddle contains any riddle's answer or alias.
        `terms` is the list from `_every_secret_term`, read once by the caller."""
        rid = int(row["id"])
        return any(leak.find_hits(v, terms) for v in (row["text"], row["theme"], row["notes"], *self._tags(rid)) if v)

    def _tags(self, riddle_id: int) -> list[str]:
        rows = self._all("SELECT tag FROM riddle_tag WHERE riddle_id = ? ORDER BY tag", (riddle_id,))
        return [r["tag"] for r in rows]

    @staticmethod
    def _cap_lists(who: Principal, aliases: object, tags: object = None) -> None:
        """A caller without answers:read may set at most MAX_ALIASES aliases at once (every alias becomes a term that
        hides words everywhere, so a long list would poison and slow every read) and MAX_TAGS tags on a riddle (a
        stored tag is tested against every answer added later)."""
        if who.can(SCOPE_ANSWERS):
            return
        if isinstance(aliases, (list, tuple)) and len(aliases) > MAX_ALIASES:
            raise Invalid(f"at most {MAX_ALIASES} aliases at once")
        if isinstance(tags, (list, tuple)) and len(tags) > MAX_TAGS:
            raise Invalid(f"at most {MAX_TAGS} tags on a riddle")

    @staticmethod
    def _new_terms(who: Principal, answer: object, aliases: object) -> list[str]:
        """The distinct answer and aliases a caller without answers:read is about to add, checked for length. A term
        shorter than leak.MIN_TERM letters would hide that word in every field for every non-reader."""
        if who.can(SCOPE_ANSWERS):
            return []
        found = [str(x) for x in ([answer] if isinstance(answer, str) else [])
                 + (list(aliases) if isinstance(aliases, (list, tuple)) else []) if str(x).strip()]
        if any(len(leak.normalise(t)[0]) < leak.MIN_TERM for t in found):
            raise Invalid(f"an answer or alias needs at least {leak.MIN_TERM} letters or digits")
        return list(dict.fromkeys(leak.normalise(t)[0] for t in found))

    def _charge_stored(self, who: Principal, texts: Iterable[str] = (), terms: int = 0) -> None:
        """Count free text a caller without answers:read stores, and terms it adds, against its lifetime quota
        (STORED_UNITS_CAP units, MAX_TERMS_PER_PRINCIPAL terms). Stored text is shown back after being tested against
        every answer, so a long word list kept in it would keep testing the answers the owner adds later. Not for
        chat, `check_text` or the hourly probes. Forbidden when over; nothing is counted then. The owner is exempt."""
        if who.can(SCOPE_ANSWERS):
            return
        items = list(texts)
        cost = self._units(items) if items else 0
        with self._tx(terms_change=False):
            row = self._one("SELECT units, terms FROM stored_quota WHERE principal = ?", (who.name,))
            used, added = (int(row["units"]), int(row["terms"])) if row else (0, 0)
            if used + cost > STORED_UNITS_CAP or added + terms > MAX_TERMS_PER_PRINCIPAL:
                raise Forbidden(f"stored text quota reached for {who.name}; the owner can reset it with "
                                f"`python3 -m riddles token reset-quota {who.name}`")
            self.conn.execute(
                "INSERT INTO stored_quota (principal, units, terms) VALUES (?,?,?)"
                " ON CONFLICT(principal) DO UPDATE SET units = units + excluded.units, terms = terms + excluded.terms",
                (who.name, cost, terms))

    def reset_quota(self, who: Principal, name: str) -> int:
        """Clear the stored-text quota of the principal called `name` (owner only). Returns the units it had used."""
        who.require(SCOPE_ANSWERS)
        who.require(SCOPE_WRITE)
        with self._tx(terms_change=False):
            row = self._one("SELECT units FROM stored_quota WHERE principal = ?", (name,))
            self.conn.execute("DELETE FROM stored_quota WHERE principal = ?", (name,))
        return int(row["units"]) if row else 0

    def _check_create_rate(self, who: Principal) -> None:
        """A caller without answers:read may create at most MAX_CREATES_PER_DAY riddles in 24 hours."""
        if who.can(SCOPE_ANSWERS):
            return
        since = (datetime.now(UTC) - timedelta(days=1)).isoformat(timespec="seconds")
        row = self._one("SELECT COUNT(*) AS n FROM riddle WHERE created_by = ? AND created_at >= ?", (who.name, since))
        if row is not None and int(row["n"]) >= MAX_CREATES_PER_DAY:
            raise Forbidden(f"at most {MAX_CREATES_PER_DAY} riddles a day for this token")

    def _present(self, who: Principal, row: sqlite3.Row, terms: list[str] | None = None) -> Row:
        """One riddle for `who`. Without answers:read the line, theme, notes and each tag are checked by substring
        against every answer, alias and old answer (not only this riddle's) and a field that hits is replaced whole by
        MESSAGE_HIDDEN, so a note naming another riddle's answer, or an answer glued to other text, is hidden.
        `terms` is the list from `_every_secret_term`; a caller that presents many rows reads it once and passes it
        in."""
        rid = int(row["id"])
        found = self._hidden_terms(who) if terms is None else terms

        def hide(value: str) -> str:
            return self._hide(found, value)  # a field that names any term is replaced whole

        out: Row = {
            "id": rid, "code": row["code"], "language": row["language"], "text": hide(row["text"]),
            "difficulty": row["difficulty"], "status": row["status"], "source": row["source"],
            "theme": hide(row["theme"]), "notes": hide(row["notes"]),
            "tags": [hide(t) for t in self._tags(rid)],
            "has_answer": bool(row["answer"]), "deleted": bool(row["deleted"]),
            "created_at": row["created_at"], "updated_at": row["updated_at"],
        }
        if who.can(SCOPE_ANSWERS):
            out["answer"] = self._unseal(row["answer"])
            aliases = self._all("SELECT alias FROM riddle_alias WHERE riddle_id = ?", (rid,))
            out["aliases"] = sorted(self._unseal(r["alias"]) for r in aliases)
        return out

    # ---- riddles --------------------------------------------------------------------------

    def next_code(self, language: str) -> str:
        prefix = "T" if language == "tl" else "E"
        numbers = [int(m.group(1)) for r in self._all("SELECT code FROM riddle WHERE code LIKE ?", (prefix + "%",))
                   if (m := re.fullmatch(prefix + r"(\d+)", r["code"]))]
        return f"{prefix}{max(numbers, default=0) + 1:02d}"

    def create_riddle(self, who: Principal, *, language: str, text: str, code: str = "", answer: str = "",
                      aliases: Sequence[str] = (), tags: Sequence[str] = (), difficulty: int | None = None,
                      theme: str = "", status: str = "draft", source: str = "user", notes: str = "",
                      reason: str = "created", strict: bool = True) -> Row:
        who.require(SCOPE_WRITE)
        self._validate(language=language, text=text, difficulty=difficulty, status=status, source=source)
        self._cap_lists(who, aliases, tags)
        terms = self._new_terms(who, answer, aliases)
        self._check_create_rate(who)
        # What is read back is hidden whole when it names a stored answer, so every text the caller writes is charged
        # before it is stored, the answer and aliases too (each becomes a term that hides words for everyone).
        self._spend_probe_budget(who, "create", [text, theme, notes, reason, *tags, answer, *aliases])
        self._charge_stored(who, [text, theme, notes, reason, *tags], len(terms))
        if strict:
            # The terms are the caller's own answer, not a stored one, so this is no probe.
            self._refuse_answer_in(True, [answer, *aliases], text=text, theme=theme, notes=notes, tags=list(tags))
        with self._tx():
            self._check_create_rate(who)  # counted in the transaction that inserts, so parallel creates cannot all pass
            code = code or self.next_code(language)
            if not CODE_RE.fullmatch(code):
                raise Invalid("code must be 1-32 letters, digits, '-' or '_'")
            if self._one("SELECT 1 FROM riddle WHERE code = ?", (code,)):
                raise Conflict(f"code {code} already exists")
            now = _now()
            cur = self.conn.execute(
                "INSERT INTO riddle (code, language, text, answer, difficulty, theme, status, source, notes,"
                " created_at, updated_at, created_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (code, language, text.strip(), self._seal(answer.strip()), difficulty, theme, status, source, notes,
                 now, now, who.name))
            rid = int(cur.lastrowid or 0)
            self._set_lists(rid, aliases, tags)
            self._version(rid, who.name, reason)
        return self.get_riddle(who, rid)

    def _validate(self, **fields: Any) -> None:
        if "language" in fields and fields["language"] not in LANGUAGES:
            raise Invalid(f"language must be one of {LANGUAGES}")
        if "text" in fields and not str(fields["text"]).strip():
            raise Invalid("text is required")
        d = fields.get("difficulty")
        if d is not None and (isinstance(d, bool) or not isinstance(d, int) or not 1 <= d <= 5):
            raise Invalid("difficulty must be 1 to 5")
        if "status" in fields and fields["status"] not in STATUSES:
            raise Invalid(f"status must be one of {STATUSES}")
        if "source" in fields and fields["source"] not in SOURCES:
            raise Invalid(f"source must be one of {SOURCES}")

    def _set_lists(self, rid: int, aliases: Sequence[str] | None, tags: Sequence[str] | None) -> None:
        if aliases is not None:
            self.conn.execute("DELETE FROM riddle_alias WHERE riddle_id = ?", (rid,))
            for a in dict.fromkeys(x.strip() for x in aliases if x.strip()):
                self.conn.execute("INSERT INTO riddle_alias (riddle_id, alias) VALUES (?,?)", (rid, self._seal(a)))
        if tags is not None:
            self.conn.execute("DELETE FROM riddle_tag WHERE riddle_id = ?", (rid,))
            for t in dict.fromkeys(x.strip().lower() for x in tags if x.strip()):
                self.conn.execute("INSERT INTO riddle_tag (riddle_id, tag) VALUES (?,?)", (rid, t))

    def _version(self, rid: int, author: str, reason: str) -> None:
        row = self._row(rid, include_deleted=True)
        self.conn.execute(
            "INSERT INTO riddle_version (riddle_id, text, answer, author, reason, created_at) VALUES (?,?,?,?,?,?)",
            (rid, row["text"], row["answer"], author, reason, _now()))

    def get_riddle(self, who: Principal, ref: Ref, include_deleted: bool = False) -> Row:
        who.require(SCOPE_READ)
        return self._present(who, self._row(ref, include_deleted))

    def update_riddle(self, who: Principal, ref: Ref, changes: Mapping[str, Any], reason: str = "edited",
                      author: str | None = None, strict: bool = True) -> Row:
        who.require(SCOPE_WRITE)
        if strict and COMPARED_FIELDS & set(changes):
            self._cap_lists(who, changes.get("aliases"), changes.get("tags"))
            self._new_terms(who, changes.get("answer"), changes.get("aliases"))  # before anything is charged
            self._spend_probe_budget(who, "edit", [*self._strings(changes.values()), reason])
        return self._update_riddle(who, ref, changes, reason, author, strict)

    def _update_riddle(self, who: Principal, ref: Ref, changes: Mapping[str, Any], reason: str, author: str | None,
                       strict: bool) -> Row:
        allowed = {*RIDDLE_EDITABLE, "aliases", "tags"}
        unknown = set(changes) - allowed
        if unknown:
            raise Invalid(f"cannot edit: {', '.join(sorted(unknown))}")
        self._validate(**{k: v for k, v in changes.items() if k in RIDDLE_EDITABLE})
        self._cap_lists(who, changes.get("aliases"), changes.get("tags"))
        terms = self._new_terms(who, changes.get("answer"), changes.get("aliases"))
        stored = self._strings(changes[k] for k in ("text", "theme", "notes", "tags") if k in changes)
        if stored or terms:
            self._charge_stored(who, [*stored, reason] if stored else [], len(terms))
        with self._tx():
            row = self._row(ref)
            rid = int(row["id"])
            if strict:
                current_answer = self._unseal(row["answer"])
                terms = [str(changes.get("answer", current_answer))]
                terms += [str(a) for a in changes["aliases"]] if "aliases" in changes else self._secret_terms(rid)[1:]
                current: dict[str, Any] = {"text": row["text"], "theme": row["theme"], "notes": row["notes"],
                                           "tags": self._tags(rid)}
                secret_changed = terms != [current_answer, *self._secret_terms(rid)[1 if current_answer else 0:]]
                # Check what is being written; if the answer itself changes, re-check every free-text field.
                to_check = {k: changes.get(k, v) for k, v in current.items() if secret_changed or k in changes}
                self._refuse_answer_in(who.can(SCOPE_ANSWERS), terms,
                                       **{k: ([str(t) for t in v] if k == "tags" else str(v))
                                          for k, v in to_check.items()})
            sets = {k: (v.strip() if isinstance(v, str) and k in ("text", "answer") else v)
                    for k, v in changes.items() if k in RIDDLE_EDITABLE}
            if "answer" in sets:
                sets["answer"] = self._seal(str(sets["answer"]))
            if sets:
                cols = ", ".join(f"{k} = ?" for k in sets)
                self.conn.execute(f"UPDATE riddle SET {cols}, updated_at = ? WHERE id = ?",
                                  (*sets.values(), _now(), rid))
            else:
                self.conn.execute("UPDATE riddle SET updated_at = ? WHERE id = ?", (_now(), rid))
            self._set_lists(rid, changes.get("aliases"), changes.get("tags"))
            if {"text", "answer"} & set(changes):
                self._version(rid, author or who.name, reason)
        return self.get_riddle(who, rid)

    def set_status(self, who: Principal, ref: Ref, status: str) -> Row:
        return self.update_riddle(who, ref, {"status": status}, reason=f"status {status}")

    def delete_riddle(self, who: Principal, ref: Ref) -> Row:
        """Soft delete. The row and its versions stay, so it can be restored."""
        who.require(SCOPE_WRITE)
        with self._tx():
            rid = int(self._row(ref)["id"])
            self.conn.execute("UPDATE riddle SET deleted = 1, updated_at = ? WHERE id = ?", (_now(), rid))
        return self.get_riddle(who, rid, include_deleted=True)

    def undelete_riddle(self, who: Principal, ref: Ref) -> Row:
        who.require(SCOPE_WRITE)
        with self._tx():
            rid = int(self._row(ref, include_deleted=True)["id"])
            self.conn.execute("UPDATE riddle SET deleted = 0, updated_at = ? WHERE id = ?", (_now(), rid))
        return self.get_riddle(who, rid)

    def list_riddles(self, who: Principal, *, language: str | None = None, status: str | None = None,
                     tag: str | None = None, q: str | None = None, include_deleted: bool = False,
                     limit: int = 100, offset: int = 0) -> Row:
        who.require(SCOPE_READ)
        where: list[str] = ["1=1"]
        args: list[Any] = []
        if not include_deleted:
            where.append("r.deleted = 0")
        if language:
            where.append("r.language = ?")
            args.append(language)
        if status:
            where.append("r.status = ?")
            args.append(status)
        terms = self._hidden_terms(who)  # once per request
        if (tag or q) and not who.can(SCOPE_ANSWERS):
            # Stored text can name an answer in old data. Matching on it would show which words are answers.
            named = [int(r["id"]) for r in self._all("SELECT * FROM riddle") if self._names_any_answer(r, terms)]
            if named:
                where.append(f"r.id NOT IN ({','.join('?' * len(named))})")
                args += named
        if tag:
            where.append("EXISTS (SELECT 1 FROM riddle_tag t WHERE t.riddle_id = r.id AND t.tag = ?)")
            args.append(tag.lower())
        if q:
            like = f"%{q.replace('%', '').replace('_', ' ')}%"
            if who.can(SCOPE_ANSWERS):
                where.append("(r.text LIKE ? OR r.code LIKE ? OR r.theme LIKE ? OR EXISTS ("
                             "SELECT 1 FROM riddle_tag t WHERE t.riddle_id = r.id AND t.tag LIKE ?))")
                args += [like, like, like, like]
            else:  # theme and tags could carry the answer in old data, so they are not searchable here
                where.append("(r.text LIKE ? OR r.code LIKE ?)")
                args += [like, like]
        clause = " AND ".join(where)
        counted = self._one(f"SELECT COUNT(*) AS n FROM riddle r WHERE {clause}", args)
        total = int(counted["n"]) if counted else 0
        rows = self._all(f"SELECT r.* FROM riddle r WHERE {clause} ORDER BY r.language, r.code LIMIT ? OFFSET ?",
                         (*args, max(1, min(limit, 500)), max(0, offset)))
        return {"total": total, "items": [self._present(who, r, terms) for r in rows]}

    def next_riddle(self, who: Principal, language: str | None = None, status: str = "approved") -> Row | None:
        """First riddle with this status whose line does not contain its own answer."""
        who.require(SCOPE_READ)
        sql, args = "SELECT * FROM riddle WHERE deleted = 0 AND status = ?", [status]
        if language:
            sql += " AND language = ?"
            args.append(language)
        for row in self._all(sql + " ORDER BY id", args):
            if not leak.find_word_hits(row["text"], self._secret_terms(int(row["id"]))):
                return self._present(who, row)
        return None

    # ---- versions -------------------------------------------------------------------------

    def versions(self, who: Principal, ref: Ref) -> list[Row]:
        who.require(SCOPE_READ)
        rid = int(self._row(ref, include_deleted=True)["id"])
        terms = self._hidden_terms(who)
        out: list[Row] = []
        for v in self._all("SELECT * FROM riddle_version WHERE riddle_id = ? ORDER BY id DESC", (rid,)):
            item: Row = {"id": v["id"], "text": self._hide(terms, v["text"]), "author": self._hide(terms, v["author"]),
                         "reason": self._hide(terms, v["reason"]), "created_at": v["created_at"]}
            if who.can(SCOPE_ANSWERS):
                item["answer"] = self._unseal(v["answer"])
            out.append(item)
        return out

    def restore_version(self, who: Principal, ref: Ref, version_id: int) -> Row:
        who.require(SCOPE_WRITE)
        rid = int(self._row(ref)["id"])
        v = self._one("SELECT * FROM riddle_version WHERE id = ? AND riddle_id = ?", (version_id, rid))
        if v is None:
            raise NotFound("version not found")
        return self.update_riddle(who, rid, {"text": v["text"], "answer": self._unseal(v["answer"])},
                                  reason=f"restored version {version_id}")

    # ---- cast -----------------------------------------------------------------------------

    def get_cast(self, who: Principal, ref: Ref) -> Row:
        who.require(SCOPE_READ)
        rid = int(self._row(ref)["id"])
        row = self._one("SELECT * FROM cast_member WHERE riddle_id = ?", (rid,))
        if row is None:
            return {f: "" for f in CAST_FIELDS}
        terms = self._hidden_terms(who)
        return {f: self._hide(terms, row[f]) for f in CAST_FIELDS}

    def set_cast(self, who: Principal, ref: Ref, cast: Mapping[str, str], strict: bool = True) -> Row:
        who.require(SCOPE_WRITE)
        unknown = set(cast) - set(CAST_FIELDS)
        if unknown:
            raise Invalid(f"unknown cast field(s): {', '.join(sorted(unknown))}")
        if strict and cast:
            self._spend_probe_budget(who, "cast", [str(v) for v in cast.values()])
            self._charge_stored(who, [str(v) for v in cast.values()])
        with self._tx():
            rid = int(self._row(ref)["id"])
            if strict:
                self._refuse_answer_in(who.can(SCOPE_ANSWERS), self._secret_terms(rid),
                                       **{f"cast {k}": str(v) for k, v in cast.items()})
            self.conn.execute("INSERT OR IGNORE INTO cast_member (riddle_id) VALUES (?)", (rid,))
            if cast:
                cols = ", ".join(f"{k} = ?" for k in cast)
                self.conn.execute(f"UPDATE cast_member SET {cols} WHERE riddle_id = ?", (*cast.values(), rid))
            self.conn.execute("UPDATE riddle SET updated_at = ? WHERE id = ?", (_now(), rid))
        return self.get_cast(who, rid)

    def prompt_export(self, who: Principal, ref: Ref) -> Row:
        """What a video prompt may use: the line and the cast. Refuses if either contains the answer."""
        who.require(SCOPE_READ)
        row = self._row(ref)
        rid = int(row["id"])
        cast_row = self._one("SELECT * FROM cast_member WHERE riddle_id = ?", (rid,))
        cast = {f: (cast_row[f] if cast_row else "") for f in CAST_FIELDS}
        if who.can(SCOPE_ANSWERS):
            terms = self._secret_terms(rid)
            named = leak.find_word_hits
        else:  # any riddle's answer, also glued to other text: this export goes into a prompt
            terms, named = self._every_secret_term(), leak.find_hits
        if named(row["text"], terms) or any(named(v, terms) for v in cast.values()):
            raise Conflict("the line or the cast contains the answer; fix it before exporting")
        return {"id": rid, "code": row["code"], "language": row["language"], "line": row["text"], "cast": cast}

    # ---- episodes -------------------------------------------------------------------------

    def record_episode(self, who: Principal, ref: Ref, number: str, **fields: Any) -> Row:
        """Record or update an episode row. Every text in it comes back hidden whole when it names an answer, so a
        caller without answers:read pays for each one before it is stored (a typical call costs a few units)."""
        who.require(SCOPE_EPISODES)
        texts = [str(number), *(v for v in fields.values() if isinstance(v, str))]
        self._spend_probe_budget(who, "episode", texts)
        self._charge_stored(who, texts)
        return self._save_episode(who, ref, number, fields)

    def _save_episode(self, who: Principal, ref: Ref, number: str, fields: Mapping[str, Any]) -> Row:
        allowed = {"project_slug", "language", "folder_path", "flow_account", "credits_spent", "final_path",
                   "posted_at", "platforms"}
        if set(fields) - allowed:
            raise Invalid(f"unknown episode field(s): {', '.join(sorted(set(fields) - allowed))}")
        if not str(number).strip():
            raise Invalid("episode number is required")
        with self._tx():
            rid = int(self._row(ref)["id"])
            self.conn.execute("INSERT OR IGNORE INTO episode (riddle_id, number) VALUES (?,?)", (rid, str(number)))
            if fields:
                cols = ", ".join(f"{k} = ?" for k in fields)
                self.conn.execute(f"UPDATE episode SET {cols} WHERE riddle_id = ? AND number = ?",
                                  (*fields.values(), rid, str(number)))
            row = self._one("SELECT * FROM episode WHERE riddle_id = ? AND number = ?", (rid, str(number)))
        return self._present_episode(who, row, self._hidden_terms(who)) if row else {}

    def episodes(self, who: Principal, ref: Ref | None = None) -> list[Row]:
        who.require(SCOPE_READ)
        terms = self._hidden_terms(who)
        if ref is None:
            return [self._present_episode(who, r, terms) for r in self._all("SELECT * FROM episode ORDER BY id")]
        rid = int(self._row(ref)["id"])
        return [self._present_episode(who, r, terms)
                for r in self._all("SELECT * FROM episode WHERE riddle_id = ? ORDER BY id", (rid,))]

    @staticmethod
    def _present_episode(who: Principal, row: sqlite3.Row, terms: list[str]) -> Row:
        """An episode row. Every text field comes from folder names or typed values, so a caller without answers:read
        gets each one that names any answer by substring ('05<answer>' too) replaced whole by MESSAGE_HIDDEN."""
        out = dict(row)
        if who.can(SCOPE_ANSWERS):
            return out
        return {k: Core._hide(terms, v) if isinstance(v, str) else v for k, v in out.items()}

    def mark_posted(self, who: Principal, ref: Ref, number: str, platforms: str, posted_at: str | None = None) -> Row:
        """Record where and when an episode was posted, and move the riddle to `used`. Never posts anything."""
        who.require(SCOPE_EPISODES)
        # The time is made here unless the caller gave one, so only what the caller wrote is charged.
        texts = [str(number), platforms, *([posted_at] if posted_at else [])]
        self._spend_probe_budget(who, "episode", texts)
        self._charge_stored(who, texts)
        episode = self._save_episode(who, ref, number, {"platforms": platforms, "posted_at": posted_at or _now()})
        with self._tx():
            self.conn.execute("UPDATE riddle SET status = 'used', updated_at = ? WHERE id = ?",
                              (_now(), int(self._row(ref)["id"])))
        return episode

    # ---- wrong guesses --------------------------------------------------------------------

    def add_wrong_guess(self, who: Principal, ref: Ref, text: str) -> list[str]:
        who.require(SCOPE_WRITE)
        text = text.strip()
        if not text:
            raise Invalid("guess is empty")
        self._spend_probe_budget(who, "guess", [text])
        self._charge_stored(who, [text])
        with self._tx():
            rid = int(self._row(ref)["id"])
            terms = self._secret_terms(rid)
            if leak.find_word_hits(text, terms) or leak.normalise(text)[0] in {leak.normalise(t)[0] for t in terms}:
                if not who.can(SCOPE_ANSWERS):
                    raise Conflict(NOT_ACCEPTED)
                raise Invalid("that guess matches the answer")
            self.conn.execute("INSERT OR IGNORE INTO wrong_guess (riddle_id, text) VALUES (?,?)", (rid, text))
        return self.wrong_guesses(who, rid)

    def wrong_guesses(self, who: Principal, ref: Ref) -> list[str]:
        who.require(SCOPE_READ)
        rid = int(self._row(ref)["id"])
        terms = self._hidden_terms(who)
        return [self._hide(terms, r["text"]) for r in
                self._all("SELECT text FROM wrong_guess WHERE riddle_id = ? ORDER BY id", (rid,))]

    def wrong_guess_items(self, who: Principal, ref: Ref) -> list[Row]:
        """The wrong guesses with their ids, each text shown as `wrong_guesses` shows it."""
        who.require(SCOPE_READ)
        rid = int(self._row(ref)["id"])
        terms = self._hidden_terms(who)
        return [{"id": int(r["id"]), "text": self._hide(terms, r["text"])} for r in
                self._all("SELECT id, text FROM wrong_guess WHERE riddle_id = ? ORDER BY id", (rid,))]

    def remove_wrong_guess(self, who: Principal, ref: Ref, guess: int | str) -> list[str]:
        """Remove one wrong guess, by its id (preferred: no text is compared) or by its text. A text is a probe: it is
        charged to the word budget before it is compared, and a stored guess that is shown to `who` as MESSAGE_HIDDEN
        is not removed by text, so removing a hidden guess looks the same as removing one that is not there."""
        who.require(SCOPE_WRITE)
        rid = int(self._row(ref)["id"])
        if isinstance(guess, str):
            self._spend_probe_budget(who, "unguess", [guess.strip()])
        with self._tx():
            if isinstance(guess, str):
                row = self._one("SELECT id, text FROM wrong_guess WHERE riddle_id = ? AND text = ?",
                                (rid, guess.strip()))
                if row is not None and self._hide(self._hidden_terms(who), row["text"]) == row["text"]:
                    self.conn.execute("DELETE FROM wrong_guess WHERE id = ?", (int(row["id"]),))
            else:
                self.conn.execute("DELETE FROM wrong_guess WHERE riddle_id = ? AND id = ?", (rid, guess))
        return self.wrong_guesses(who, rid)

    # ---- checks ---------------------------------------------------------------------------

    def check_text(self, who: Principal, ref: Ref, text: str) -> Row:
        """Does `text` (a prompt, caption or file body) contain the answer?

        A caller with answers:read gets the hit count and positions. Any other caller gets `ok` and a fixed message
        only: a count or an offset would tell it how much of a probe text matched. Text is capped at MAX_CHECK_CHARS
        and callers without answers:read are charged per word against WORD_BUDGET_PER_HOUR.
        """
        who.require(SCOPE_READ)
        if len(text) > MAX_CHECK_CHARS:
            raise Invalid(f"text is too long to check (limit {MAX_CHECK_CHARS} characters)")
        rid = int(self._row(ref)["id"])
        target = leak.text_hash(text)
        # Counted first and committed on its own, so an attempt is on record even if the matching below raises.
        entry = self._spend_probe_budget(who, "check", [text], riddle_id=rid, target=target)
        hits = leak.find_hits(text, self._secret_terms(rid))
        with self._tx(terms_change=False):
            if entry is None:
                self.conn.execute(
                    "INSERT INTO leak_check (riddle_id, target, ok, hit_count, checked_by, created_at)"
                    " VALUES (?,?,?,?,?,?)", (rid, target, int(not hits), len(hits), who.name, _now()))
            else:
                self.conn.execute("UPDATE leak_check SET ok = ?, hit_count = ? WHERE id = ?",
                                  (int(not hits), len(hits), entry))
        if not who.can(SCOPE_ANSWERS):
            return {"ok": not hits, "message": CHECK_MESSAGE}
        return {"riddle_id": rid, "ok": not hits, "hit_count": len(hits), "hits": hits}

    def checks(self, who: Principal, ref: Ref) -> list[Row]:
        """Save-time warnings for one riddle. Messages never contain the answer."""
        who.require(SCOPE_READ)
        row = self._row(ref)
        rid = int(row["id"])
        text, terms = row["text"], self._secret_terms(rid)
        out: list[Row] = []
        if not row["answer"]:
            out.append({"code": "missing_answer", "severity": "warn", "message": "no answer set"})
        if leak.find_word_hits(text, terms):
            out.append({"code": "answer_in_line", "severity": "error", "message": "the line names the answer"})
        cast_row = self._one("SELECT * FROM cast_member WHERE riddle_id = ?", (rid,))
        if cast_row and any(leak.find_word_hits(cast_row[f], terms) for f in CAST_FIELDS):
            out.append({"code": "answer_in_cast", "severity": "error", "message": "the cast names the answer"})
        seconds = len(text.split()) / WORDS_PER_SECOND
        if seconds > MAX_SPOKEN_SECONDS:
            out.append({"code": "too_long", "severity": "warn",
                        "message": f"about {seconds:.1f}s spoken; the window is {MAX_SPOKEN_SECONDS:.0f}s"})
        lowered = text.casefold()
        if any(word in lowered for word in BANNED_IMAGERY):
            out.append({"code": "banned_imagery", "severity": "warn", "message": "line mentions banned imagery"})
        for dup in self.find_duplicates(who, text, exclude=rid, caller_text=False):
            out.append({"code": "near_duplicate", "severity": "warn",
                        "message": f"close to {dup['code']} ({dup['ratio']:.0%})"})
        return out

    def find_duplicates(self, who: Principal, text: str, exclude: int | None = None, *,
                        caller_text: bool = True) -> list[Row]:
        """Riddles whose line is close to `text`. A caller without answers:read gets the similarity rounded to the
        nearest 0.1, and riddles whose stored text, theme, notes or tags name any riddle's answer are left out.

        `caller_text` is False when `text` came from the store or a model, not from the caller: it is then neither
        capped nor charged. Otherwise it is capped at MAX_CHECK_CHARS and charged to the word budget.
        """
        who.require(SCOPE_READ)
        if caller_text:
            if len(text) > MAX_CHECK_CHARS:  # also for the owner: the comparison below is quadratic in the length
                raise Invalid(f"text is too long (limit {MAX_CHECK_CHARS} characters)")
            self._spend_probe_budget(who, "duplicates", [text])
        target = leak.normalise(text)[0]
        terms = self._hidden_terms(who)  # once per request
        found: list[Row] = []
        for r in self._all("SELECT * FROM riddle WHERE deleted = 0"):
            if r["id"] == exclude or (not who.can(SCOPE_ANSWERS) and self._names_any_answer(r, terms)):
                continue
            ratio = difflib.SequenceMatcher(None, target, leak.normalise(r["text"])[0]).ratio()
            if ratio >= DUPLICATE_RATIO:
                found.append({"id": r["id"], "code": r["code"],
                              "ratio": ratio if who.can(SCOPE_ANSWERS) else round(ratio, 1)})
        return sorted(found, key=lambda d: (-d["ratio"], d["code"]))

    # ---- AI support: pending changes, spend, chat --------------------------------------------

    def propose_change(self, who: Principal, ref: Ref, fields: Mapping[str, Any], reason: str, author: str) -> Row:
        """Store an AI suggestion. It changes nothing until accept_change."""
        who.require(SCOPE_AI)
        allowed = {*RIDDLE_EDITABLE, "aliases", "tags"}
        if not fields or set(fields) - allowed:
            raise Invalid("a change needs at least one editable field")
        self._validate(**{k: v for k, v in fields.items() if k in RIDDLE_EDITABLE})
        self._cap_lists(who, fields.get("aliases"), fields.get("tags"))
        # A short alias would block every chat message.
        self._new_terms(who, fields.get("answer"), fields.get("aliases"))
        if not who.can(SCOPE_ANSWERS):
            open_now = self._one("SELECT COUNT(*) AS n FROM pending_change WHERE status = 'pending' AND principal = ?",
                                 (who.name,))
            if open_now is not None and int(open_now["n"]) >= MAX_OPEN_PROPOSALS:
                raise Invalid(f"at most {MAX_OPEN_PROPOSALS} open proposals; accept or reject some first")
        # Every field and the reason are written text: charge them all. The author is the server's own label.
        self._spend_probe_budget(who, "propose", [*self._strings(fields.values()), reason])
        self._charge_stored(who, [*self._strings(fields[k] for k in ("text", "theme", "notes", "tags") if k in fields),
                                  reason])
        with self._tx():
            rid = int(self._row(ref)["id"])
            terms = self._secret_terms(rid)
            if "answer" in fields:
                terms = [str(fields["answer"]), *terms[1:]]
            self._refuse_answer_in(who.can(SCOPE_ANSWERS), terms,
                                   **{k: (v if isinstance(v, str) else [str(x) for x in v])
                                      for k, v in fields.items() if k in ("text", "theme", "notes", "tags")})
            if who.can(SCOPE_ANSWERS):
                reason = leak.redact(reason, terms)
            # Otherwise the reason is stored as written and hidden whole when read, never kept with marks in it.
            cur = self.conn.execute(
                "INSERT INTO pending_change (riddle_id, fields, author, reason, created_at, principal)"
                " VALUES (?,?,?,?,?,?)",
                (rid, self._seal(json.dumps(dict(fields), ensure_ascii=False)), author, reason, _now(), who.name))
        return self.get_change(who, int(cur.lastrowid or 0))

    def get_change(self, who: Principal, change_id: int) -> Row:
        who.require(SCOPE_READ)
        row = self._one("SELECT * FROM pending_change WHERE id = ?", (change_id,))
        if row is None:
            raise NotFound("change not found")
        return self._present_change(who, row, self._hidden_terms(who))

    def _present_change(self, who: Principal, row: sqlite3.Row, terms: list[str]) -> Row:
        """One stored proposal. Without answers:read the proposed answer and aliases are dropped and every other
        text (fields, tags, reason, author) is redacted by substring against `terms`."""
        fields: Row = json.loads(self._unseal(row["fields"]))
        if not who.can(SCOPE_ANSWERS):
            fields.pop("answer", None)
            fields.pop("aliases", None)
            fields = {k: [self._hide(terms, str(x)) for x in v] if isinstance(v, list)
                      else self._hide(terms, v) if isinstance(v, str) else v for k, v in fields.items()}
        return {"id": row["id"], "riddle_id": int(row["riddle_id"]), "fields": fields,
                "author": self._hide(terms, row["author"]), "reason": self._hide(terms, row["reason"]),
                "status": row["status"], "created_at": row["created_at"]}

    def pending_changes(self, who: Principal, ref: Ref | None = None) -> list[Row]:
        who.require(SCOPE_READ)
        if ref is None:
            rows = self._all("SELECT * FROM pending_change WHERE status = 'pending' ORDER BY id")
        else:
            rows = self._all("SELECT * FROM pending_change WHERE status = 'pending' AND riddle_id = ? ORDER BY id",
                             (int(self._row(ref)["id"]),))
        terms = self._hidden_terms(who)  # once for every row
        return [self._present_change(who, r, terms) for r in rows]

    def accept_change(self, who: Principal, change_id: int) -> Row:
        """Apply a pending change. One transaction: if the edit fails (for example the answer changed since the
        proposal and the new text now names it), the change stays pending."""
        who.require(SCOPE_WRITE)
        self._spend_probe_budget(who, "accept")
        with self._tx():
            row = self._one("SELECT * FROM pending_change WHERE id = ?", (change_id,))
            if row is None:
                raise NotFound("change not found")
            if row["status"] != "pending":
                raise Conflict(f"change already {row['status']}")
            self._update_riddle(who, int(row["riddle_id"]), json.loads(self._unseal(row["fields"])),
                                row["reason"] or "accepted AI change", row["author"], True)
            self.conn.execute("UPDATE pending_change SET status = 'accepted', decided_at = ? WHERE id = ?",
                              (_now(), change_id))
            return self.get_riddle(who, int(row["riddle_id"]))

    def reject_change(self, who: Principal, change_id: int) -> Row:
        who.require(SCOPE_WRITE)
        with self._tx():
            row = self._one("SELECT status FROM pending_change WHERE id = ?", (change_id,))
            if row is None:
                raise NotFound("change not found")
            if row["status"] != "pending":
                raise Conflict(f"change already {row['status']}")
            self.conn.execute("UPDATE pending_change SET status = 'rejected', decided_at = ? WHERE id = ?",
                              (_now(), change_id))
        return self.get_change(who, change_id)

    def secret_for_ai(self, who: Principal, ref: Ref) -> tuple[str, list[str]]:
        """The answer and aliases, for server-side AI features only (rate, guesses). Needs ai:use and write.

        The AI layer must pass the result to the model and must filter the model's output with
        `scrub_for` before it reaches a caller without answers:read.
        """
        who.require(SCOPE_AI)
        who.require(SCOPE_WRITE)
        rid = int(self._row(ref)["id"])
        terms = self._secret_terms(rid)
        return (terms[0] if terms else ""), terms[1:]

    def names_answer(self, who: Principal, ref: Ref, text: str) -> bool:
        """True if `text` contains the riddle's answer or an alias as a whole word. For vetting AI output."""
        who.require(SCOPE_AI)
        self._spend_probe_budget(who, "names", [text])
        return bool(leak.find_word_hits(text, self._secret_terms(int(self._row(ref)["id"]))))

    def answer_exists(self, who: Principal, answer: str) -> bool:
        """True if another live riddle already has this answer or alias. Needs write and, without answers:read,
        spends the probe budget, because the result tells whether a chosen word is an existing answer."""
        who.require(SCOPE_WRITE)
        self._spend_probe_budget(who, "exists", [answer])
        wanted = leak.normalise(answer)[0]
        if not wanted:
            return False
        for r in self._all("SELECT answer FROM riddle WHERE deleted = 0 AND answer != ''"):
            if leak.normalise(self._unseal(r["answer"]))[0] == wanted:
                return True
        return False

    def scrub_for(self, who: Principal, ref: Ref | None, text: str) -> str:
        """Remove every riddle's answer from `text` unless `who` may read answers.

        `ref` is the riddle the text is about, or None. It makes no difference to the result: free text can name
        any riddle's answer, so the redaction always covers all of them (see `redact_for_model`).
        """
        if ref is not None:
            self._row(ref, include_deleted=True)
        return text if who.can(SCOPE_ANSWERS) else self._redact_everywhere(text)

    def _every_secret_term(self, pending: bool = False) -> list[str]:
        """Every stored answer and alias, deduplicated. Private: used to redact, never returned.

        Besides the current answers and aliases this takes every old answer in the version history, so a word the
        owner has since replaced is still hidden. Old words shorter than leak.MIN_TERM are left out: they would hide
        ordinary words. The answers and aliases in stored change proposals come only with `pending=True`, for a caller
        with answers:read and for a prompt to a model: a proposal by any ai:use token is not yet an answer, and
        counting it for everyone would let a token hide common words everywhere. An accepted change is already the
        riddle's answer or alias, so it is in the list either way.

        The decrypted list is kept until a write that can change it (see `_tx`), so a read decrypts nothing.
        """
        with self._lock:
            cache = self._terms_cache
            seen = self._data_version()  # read BEFORE loading: a commit in between only makes the next read reload
            if self._terms_dirty:  # inside a write that may have changed it: look again, keep nothing
                base, extra = self._load_terms()
            elif cache is not None and seen is not None and cache[0] == self._terms_version and cache[1] == seen:
                base, extra = cache[2], cache[3]
            else:  # a write by this Core, a commit by another connection, or a failed check: load again
                base, extra = self._load_terms()
                self._terms_cache = (self._terms_version, seen, base, extra)
        return [*base, *extra] if pending else list(base)

    def _load_terms(self) -> tuple[list[str], list[str]]:
        """The decrypted terms: those of the riddles and their history, and those only proposed."""
        leak.forget_terms()
        current = [self._unseal(r["answer"]) for r in self._all("SELECT answer FROM riddle WHERE answer != ''")]
        current += [self._unseal(r["alias"]) for r in self._all("SELECT alias FROM riddle_alias")]
        old = [self._unseal(r["answer"]) for r in self._all("SELECT answer FROM riddle_version WHERE answer != ''")]
        proposed: list[str] = []
        for r in self._all("SELECT fields FROM pending_change"):
            fields: Row = json.loads(self._unseal(r["fields"]))
            proposed += self._strings([fields.get("answer"), fields.get("aliases")])
        seen: set[str] = set()

        def unique(terms: list[str], shortest: int) -> list[str]:
            out: list[str] = []
            for term in terms:
                key = leak.normalise(term)[0]
                if key and len(key) >= shortest and key not in seen:
                    seen.add(key)
                    out.append(term)
            return out

        base = unique(current, 1) + unique(old, leak.MIN_TERM)
        return base, unique(proposed, leak.MIN_TERM)

    def _redact_everywhere(self, text: str, pending: bool = False) -> str:
        terms = self._every_secret_term(pending)
        return leak.redact(text, terms) if terms and text else text

    def redact_for_model(self, who: Principal, text: str) -> str:
        """`text` with every riddle's answer and aliases removed, for a prompt to a remote model. Returns text only.

        All riddles, not one: riddle text and free text (a chat message, a tool result) may name another riddle's
        answer. Old answers from the version history and from stored proposals are removed too. No term is ever
        returned to the caller.
        """
        who.require(SCOPE_AI)
        return self._redact_everywhere(text, pending=True)

    def record_ai_run(self, feature: str, model: str, tokens: int = 0, cost: float = 0.0,
                      principal: str = "admin") -> None:
        """Log one model call against the principal (token name) that caused it."""
        with self._tx(terms_change=False):
            self.conn.execute("INSERT INTO ai_run (feature, model, tokens, cost, created_at, principal)"
                              " VALUES (?,?,?,?,?,?)", (feature, model, tokens, cost, _now(), principal))

    def ai_spend_today(self, principal: str | None = None) -> float:
        """Cost units spent since 00:00 UTC, by one principal name or (None) by everyone."""
        day = datetime.now(UTC).date().isoformat()
        if principal is None:
            row = self._one("SELECT COALESCE(SUM(cost), 0) AS c FROM ai_run WHERE created_at >= ?", (day,))
        else:
            row = self._one("SELECT COALESCE(SUM(cost), 0) AS c FROM ai_run WHERE created_at >= ? AND principal = ?",
                            (day, principal))
        return float(row["c"]) if row else 0.0

    def spend_chat_budget(self, who: Principal, message: str) -> None:
        """Charge one chat message to `who`'s hourly word budget, before the message is stored, redacted or sent to
        a model. Redaction and a model's reply can show whether a typed word was hidden, so a long message of
        candidate words would test them all at once. A caller with answers:read is exempt. Raises Invalid for a
        message over MAX_CHAT_CHARS and Forbidden when the message costs more than what is left."""
        self._spend_probe_budget(who, "chat", [message], max_chars=MAX_CHAT_CHARS)

    def shown_message(self, who: Principal, text: str, pending: bool = False) -> str:
        """`text` as it may be stored and shown back to `who`. A caller without answers:read gets one fixed
        placeholder when redaction would change the message at all, never the text with '[hidden]' marks, because
        the marks show where a typed word matched an answer. `pending` also counts the terms of stored proposals,
        which a prompt to a model and a session title must not carry either."""
        return text if who.can(SCOPE_ANSWERS) else self._hide(self._every_secret_term(pending), text)

    def chat_title(self, who: Principal, message: str) -> str:
        """The title of a new chat session: the first 40 characters of the message. A caller without answers:read
        gets MESSAGE_HIDDEN whole when the message names any term, proposals included (never a '[hidden]' mark, which
        would show where a word matched); the owner gets the redacted text."""
        text = message.strip()
        if who.can(SCOPE_ANSWERS):
            return self._redact_everywhere(text, pending=True)[:40]
        held = self.shown_message(who, text, pending=True)
        return held if held != text else text[:40]

    def shown_reply(self, who: Principal, text: str) -> str:
        """The model's reply as it may be stored and shown to `who`. A caller without answers:read is charged the
        reply's words like a typed message, and gets MESSAGE_HIDDEN when the charge does not fit in what is left or
        when redaction would change the reply at all: a reply that lists candidates shows by the '[hidden]' mark
        which one matched, and a copy of it in another form (ROT13) would survive. Others get the text as is."""
        if who.can(SCOPE_ANSWERS):
            return text
        try:
            self._spend_probe_budget(who, "reply", [text], max_chars=max(len(text), MAX_CHAT_CHARS))
        except Forbidden:
            return MESSAGE_HIDDEN
        return self.shown_message(who, text)

    def create_session(self, who: Principal, title: str = "", riddle_id: int | None = None) -> Row:
        """Open a chat session owned by `who`. The title is redacted for everyone, so a typed answer never becomes
        a stored title."""
        who.require(SCOPE_AI)
        reader = who.can(SCOPE_ANSWERS)
        title = self._redact_everywhere(title, pending=True) if reader else self.shown_message(who, title)
        with self._tx(terms_change=False):
            cur = self.conn.execute(
                "INSERT INTO chat_session (title, riddle_id, owner, created_at, decided) VALUES (?,?,?,?,?)",
                (title, riddle_id, who.name, _now(), int(not reader)))
        return {"id": int(cur.lastrowid or 0), "title": title, "riddle_id": riddle_id}

    def _visible_session(self, who: Principal, session_id: int) -> bool:
        """A session is visible to its owner and to a caller with answers:read."""
        row = self._one("SELECT owner FROM chat_session WHERE id = ?", (session_id,))
        return row is not None and (row["owner"] == who.name or who.can(SCOPE_ANSWERS))

    def sessions(self, who: Principal) -> list[Row]:
        """The caller's own sessions, newest first. A caller with answers:read sees everyone's. A title of a caller
        without answers:read was hidden or shown once, when it was written, and is not compared with the terms again
        (a word added later would otherwise be tested for nothing by reading); only a row from before that is."""
        who.require(SCOPE_AI)
        if who.can(SCOPE_ANSWERS):
            rows = self._all("SELECT * FROM chat_session ORDER BY id DESC LIMIT 50")
            return [{k: v for k, v in dict(r).items() if k != "decided"} for r in rows]
        rows = self._all("SELECT * FROM chat_session WHERE owner = ? ORDER BY id DESC LIMIT 50", (who.name,))
        terms = self._hidden_terms(who) if any(not r["decided"] for r in rows) else []
        return [{**{k: v for k, v in dict(r).items() if k != "decided"},
                 "title": r["title"] if r["decided"] else self._hide(terms, r["title"])} for r in rows]

    def add_message(self, who: Principal, session_id: int, role: str, content: str) -> None:
        """Store one chat row. For a caller without answers:read the row is hidden or shown here, once, and stored
        that way (MESSAGE_HIDDEN whole, never with marks): reading never compares it with the terms again."""
        who.require(SCOPE_AI)
        if not self._visible_session(who, session_id):  # someone else's session looks like a missing one
            raise NotFound("session not found")
        reader = who.can(SCOPE_ANSWERS)
        stored = content if reader else self._hide(self._hidden_terms(who), content)
        with self._tx(terms_change=False):
            self.conn.execute(
                "INSERT INTO chat_message (session_id, role, content, created_at, decided) VALUES (?,?,?,?,?)",
                (session_id, role, stored, _now(), int(not reader)))

    def messages(self, who: Principal, session_id: int) -> list[Row]:
        """The messages of one session. Empty if it is not the caller's. A row of a caller without answers:read was
        decided when it was written (see `add_message`) and comes back as stored; only a row from before that is
        compared with the current terms, and a hit becomes MESSAGE_HIDDEN whole."""
        who.require(SCOPE_AI)
        if not self._visible_session(who, session_id):
            return []
        rows = self._all("SELECT role, content, created_at, decided FROM chat_message WHERE session_id = ? ORDER BY id",
                         (session_id,))
        reader = who.can(SCOPE_ANSWERS)
        terms = self._hidden_terms(who) if not reader and any(not r["decided"] for r in rows) else []
        return [{"role": r["role"], "content": r["content"] if r["decided"] else self._hide(terms, r["content"]),
                 "created_at": r["created_at"]} for r in rows]

    # ---- meta, backup ---------------------------------------------------------------------

    def enable_vault(self, who: Principal, vault: Vault) -> int:
        """Encrypt every answer, alias, version answer and pending change in place. One transaction.

        Needs answers:read and riddles:write. Returns the number of values sealed. Safe to run twice:
        values already sealed are skipped.
        """
        who.require(SCOPE_ANSWERS)
        who.require(SCOPE_WRITE)
        if self._vault is not None or self.vault_header() is not None:
            raise Conflict("the database already uses a vault; use rekey to change the passphrase")
        sealed = 0
        with self._tx():
            for table, column, key in (("riddle", "answer", "id"), ("riddle_version", "answer", "id"),
                                       ("pending_change", "fields", "id")):
                for row in self._all(f"SELECT {key} AS k, {column} AS v FROM {table}"):
                    if row["v"] and not is_sealed(row["v"]):
                        self.conn.execute(f"UPDATE {table} SET {column} = ? WHERE {key} = ?",
                                          (vault.seal(row["v"]), row["k"]))
                        sealed += 1
            for row in self._all("SELECT riddle_id, alias FROM riddle_alias"):
                if not is_sealed(row["alias"]):
                    self.conn.execute("UPDATE riddle_alias SET alias = ? WHERE riddle_id = ? AND alias = ?",
                                      (vault.seal(row["alias"]), row["riddle_id"], row["alias"]))
                    sealed += 1
            self.conn.execute("INSERT INTO meta (key, value) VALUES ('vault', ?) "
                              "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (json.dumps(vault.header),))
        self._vault = vault
        self._terms_cache = None  # the key changed: decrypt again
        leak.forget_terms()
        return sealed

    def rekey(self, who: Principal, new_vault: Vault) -> int:
        """Re-encrypt everything under a new passphrase (a new Vault). One transaction."""
        who.require(SCOPE_ANSWERS)
        who.require(SCOPE_WRITE)
        old = self._vault
        if old is None:
            raise Conflict("the database does not use a vault yet")
        count = 0
        with self._tx():
            for table, column, key in (("riddle", "answer", "id"), ("riddle_version", "answer", "id"),
                                       ("pending_change", "fields", "id")):
                for row in self._all(f"SELECT {key} AS k, {column} AS v FROM {table}"):
                    if row["v"]:
                        self.conn.execute(f"UPDATE {table} SET {column} = ? WHERE {key} = ?",
                                          (new_vault.seal(old.open(row["v"])), row["k"]))
                        count += 1
            for row in self._all("SELECT riddle_id, alias FROM riddle_alias"):
                self.conn.execute("UPDATE riddle_alias SET alias = ? WHERE riddle_id = ? AND alias = ?",
                                  (new_vault.seal(old.open(row["alias"])), row["riddle_id"], row["alias"]))
                count += 1
            self.conn.execute("UPDATE meta SET value = ? WHERE key = 'vault'", (json.dumps(new_vault.header),))
        self._vault = new_vault
        self._terms_cache = None  # the key changed: decrypt again
        leak.forget_terms()
        return count

    def get_meta(self, key: str) -> str:
        row = self._one("SELECT value FROM meta WHERE key = ?", (key,))
        return str(row["value"]) if row else ""

    def set_meta(self, key: str, value: str) -> None:
        with self._tx():
            self.conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                              "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def backup(self, who: Principal, folder: Path, keep: int = 14) -> Path:
        """Copy the database to `folder/riddles-<utc stamp>.db` (owner-only) and prune old copies."""
        who.require(SCOPE_WRITE)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"riddles-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.db"
        with self._lock:
            dest = sqlite3.connect(target)
            try:
                self.conn.backup(dest)
            finally:
                dest.close()
        target.chmod(0o600)
        for old in sorted(folder.glob("riddles-*.db"))[:-keep]:
            old.unlink()
        return target

    def backup_if_due(self, who: Principal, folder: Path, hours: int = 24, keep: int = 14) -> Path | None:
        """Make a backup unless one newer than `hours` hours exists. Returns the new file or None."""
        newest = max(folder.glob("riddles-*.db"), key=lambda f: f.stat().st_mtime, default=None) \
            if folder.exists() else None
        if newest is not None and datetime.now(UTC).timestamp() - newest.stat().st_mtime < hours * 3600:
            return None
        return self.backup(who, folder, keep)

    def stats(self, who: Principal) -> Row:
        who.require(SCOPE_READ)
        by_status = {r["status"]: r["n"] for r in self._all(
            "SELECT status, COUNT(*) AS n FROM riddle WHERE deleted = 0 GROUP BY status")}
        by_language = {r["language"]: r["n"] for r in self._all(
            "SELECT language, COUNT(*) AS n FROM riddle WHERE deleted = 0 GROUP BY language")}
        return {"by_status": by_status, "by_language": by_language, "ai_spend_today": self.ai_spend_today()}
