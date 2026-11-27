"""Leak check: does a text contain a protected term? Pure functions, no I/O.

Gotchas:
- Matching is on normalised text (lowercase, accents removed, punctuation and spacing ignored) so
  "Mir-ror", "MIRROR" and "mirrór" all match "mirror".
- Hits are positions in the ORIGINAL text. The matched term is never returned or logged.
- Terms shorter than 3 normalised characters match as whole words only (too many false hits otherwise).
- find_hits is strict: a term matches inside longer words and across spacing, on purpose, for captions
  and prompts. find_word_hits matches whole words only and is used for the riddle line and output redaction.
"""
from __future__ import annotations

import hashlib
import unicodedata
from functools import lru_cache

MIN_TERM = 3


def _fold(ch: str) -> list[str]:
    """The normalised characters one source character stands for: letters and digits, lowercase, no accents.

    One source character can give none ("-"), one ("A") or several ("ss" for "ß", "fi" for "ﬁ"). Case folding can
    also add a combining mark ("İ"), so marks are dropped after folding, not before.
    """
    return [c for c in unicodedata.normalize("NFKD", ch).casefold() if c.isalnum() and not unicodedata.combining(c)]


def normalise(text: str) -> tuple[str, list[int]]:
    """Return (letters and digits only, lowercase, no accents) plus each char's index in `text`.

    The two results always have the same length: one index entry per normalised character.
    """
    out: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(text):
        for part in _fold(ch):
            out.append(part)
            index.append(i)
    return "".join(out), index


@lru_cache(maxsize=8192)
def _needle(term: str) -> str:
    """The normalised form of a protected term, worked out once per distinct term, not once per text it is tried on."""
    return normalise(term)[0]


def forget_terms() -> None:
    """Drop the normalised forms kept by `_needle`, so a decrypted term does not outlive the cache or the key."""
    _needle.cache_clear()


def find_hits(text: str, terms: list[str]) -> list[dict[str, int]]:
    """Every occurrence of any term, as {start, end} in `text` (end exclusive). Sorted, no term echoed."""
    flat, index = normalise(text)
    hits: list[dict[str, int]] = []
    needles = [_needle(t) for t in terms]
    short = [t for t, n in zip(terms, needles, strict=True) if 0 < len(n) < MIN_TERM]
    if short:
        hits += find_word_hits(text, short)
    for needle in needles:
        if len(needle) < MIN_TERM:
            continue
        at = flat.find(needle)
        while at != -1:
            hits.append({"start": index[at], "end": index[at + len(needle) - 1] + 1})
            at = flat.find(needle, at + 1)
    return sorted(hits, key=lambda h: (h["start"], h["end"]))


def _word_map(text: str) -> tuple[str, list[int], list[int]]:
    """Letters and digits only (like normalise), the original index of each, and the word number of each.

    "Mir-ror" is two words, so its letters get two word numbers; the match logic joins them again.
    """
    flat: list[str] = []
    index: list[int] = []
    word: list[int] = []
    current = -1
    in_word = False
    for i, ch in enumerate(text):
        parts = _fold(ch)
        if parts:
            if not in_word:
                current += 1
                in_word = True
            for part in parts:
                flat.append(part)
                index.append(i)
                word.append(current)
        elif not unicodedata.combining(ch):
            in_word = False
    return "".join(flat), index, word


def words(text: str) -> list[str]:
    """The normalised words of `text` in order: "Mir-ror, ÉCHO" gives ["mir", "ror", "echo"]."""
    flat, _, number = _word_map(text)
    out: list[str] = []
    for ch, n in zip(flat, number, strict=True):
        if n == len(out):
            out.append(ch)
        else:
            out[n] += ch
    return out


def find_word_hits(text: str, terms: list[str]) -> list[dict[str, int]]:
    """Occurrences of any term that start at a word start and end at a word end. "ice" is not in "voice".

    Spacing and punctuation inside the term are ignored, so "Mir-ror", "mir ror" and "mirror" all match
    "mirror", and "hollowbone" matches "hollow bone". A term of 4+ letters may also end inside a longer
    word ("mirrors"). Terms of any length count, even two letters.
    """
    flat, index, word = _word_map(text)
    hits: list[dict[str, int]] = []
    for term in terms:
        needle = _needle(term)
        if not needle:
            continue
        at = flat.find(needle)
        while at != -1:
            last = at + len(needle) - 1
            starts_word = at == 0 or word[at] != word[at - 1]
            ends_word = last == len(flat) - 1 or word[last + 1] != word[last]
            if starts_word and (ends_word or len(needle) >= 4):
                hits.append({"start": index[at], "end": index[last] + 1})
            at = flat.find(needle, at + 1)
    return sorted(hits, key=lambda h: (h["start"], h["end"]))


def contains_term(text: str, terms: list[str]) -> bool:
    return bool(find_hits(text, terms))


def redact(text: str, terms: list[str], mark: str = "[hidden]", words: bool = False) -> str:
    """Replace every hit with `mark`. Overlapping hits are merged."""
    hits = find_word_hits(text, terms) if words else find_hits(text, terms)
    if not hits:
        return text
    merged: list[list[int]] = []
    for h in hits:
        if merged and h["start"] <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], h["end"])
        else:
            merged.append([h["start"], h["end"]])
    out: list[str] = []
    last = 0
    for start, end in merged:
        out.append(text[last:start])
        out.append(mark)
        last = end
    out.append(text[last:])
    return "".join(out)


def text_hash(text: str) -> str:
    """Short stable id for a checked text, so logs can refer to it without storing it."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
