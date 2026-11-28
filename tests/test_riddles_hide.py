"""Stored free text (versions, cast, wrong guesses, pending changes) is redacted for a caller without answers:read
against EVERY riddle's answer by substring, not only against its own as whole words.
Every answer is a made-up fixture."""
import json
import unittest
from typing import Any
from unittest import mock

from riddles import leak
from riddles.core import Core
from riddles.db import connect
from riddles.models import Conflict, Principal, admin, with_scopes

ANSWER = "zzfixtureanswerzz"
OTHER = "zzotheranswerzz"
OLD = "zzoldanswerzz"
LINE = "I hum in the dark and nobody sees my face."

OPEN: list[Core] = []


def tearDownModule() -> None:
    for core in OPEN:
        core.conn.close()


def leaks(value: Any, *terms: str) -> bool:
    """True if the normalised JSON of `value` contains any normalised term."""
    flat = leak.normalise(json.dumps(value, ensure_ascii=False))[0]
    return any(leak.normalise(t)[0] in flat for t in terms)


class HideTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = Core(connect(":memory:"))
        OPEN.append(self.core)
        self.boss = admin()
        self.ann: Principal = with_scopes("ann", ("riddles:read", "riddles:write", "ai:use"))
        a = self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER, code="E01")
        self.core.create_riddle(self.boss, language="en", text="A second line.", answer=OTHER, code="E02")
        self.rid = int(a["id"])
        self.texts = [f"he said {OTHER} twice", f"05{OTHER}x", "ZZOTHÉRANSWERZZ in capitals", f"it was the {ANSWER}"]

    def seed_versions(self) -> None:
        for t in self.texts:
            self.core.conn.execute(
                "INSERT INTO riddle_version (riddle_id, text, answer, author, reason, created_at) VALUES (?,?,?,?,?,?)",
                (self.rid, t, ANSWER, f"by {OTHER}", f"05{OTHER}", "2026-01-01T00:00:00+00:00"))

    def seed_cast(self) -> None:
        self.core.conn.execute("INSERT INTO cast_member (riddle_id) VALUES (?)", (self.rid,))
        fields = ("line", "loc", "victim", "voice")
        for field, t in zip(fields, self.texts, strict=True):
            self.core.conn.execute(f"UPDATE cast_member SET {field} = ? WHERE riddle_id = ?", (t, self.rid))

    def seed_guesses(self) -> None:
        for t in self.texts:
            self.core.conn.execute("INSERT INTO wrong_guess (riddle_id, text) VALUES (?,?)", (self.rid, t))

    def seed_changes(self) -> None:
        for t in self.texts:
            fields = {"text": t, "notes": f"05{OTHER}", "tags": [t, "plain"], "answer": OLD, "aliases": [OLD]}
            self.core.conn.execute(
                "INSERT INTO pending_change (riddle_id, fields, author, reason, created_at) VALUES (?,?,?,?,?)",
                (self.rid, json.dumps(fields), f"bot {OTHER}", t, "2026-01-01T00:00:00+00:00"))

    def test_versions_hide_every_answer_for_a_non_reader_and_keep_it_for_admin(self) -> None:
        self.seed_versions()
        shown = self.core.versions(self.ann, self.rid)
        self.assertEqual(len(shown), 5)  # the four seeded ones and the one made on create
        self.assertFalse(leaks(shown, ANSWER, OTHER))
        self.assertTrue(all("answer" not in v for v in shown))
        full = self.core.versions(self.boss, self.rid)
        self.assertEqual({v["text"] for v in full}, {LINE, *self.texts})
        self.assertIn(OTHER, full[0]["reason"])

    def test_cast_hides_every_answer_for_a_non_reader_and_keeps_it_for_admin(self) -> None:
        self.seed_cast()
        shown = self.core.get_cast(self.ann, self.rid)
        self.assertFalse(leaks(shown, ANSWER, OTHER))
        full = self.core.get_cast(self.boss, self.rid)
        self.assertEqual([full["line"], full["loc"], full["victim"], full["voice"]], self.texts)

    def test_wrong_guesses_hide_every_answer_for_a_non_reader_and_keep_it_for_admin(self) -> None:
        self.seed_guesses()
        shown = self.core.wrong_guesses(self.ann, self.rid)
        self.assertEqual(len(shown), 4)
        self.assertFalse(leaks(shown, ANSWER, OTHER))
        self.assertEqual(self.core.wrong_guesses(self.boss, self.rid), self.texts)

    def test_pending_changes_hide_every_answer_for_a_non_reader_and_keep_it_for_admin(self) -> None:
        self.seed_changes()
        shown = self.core.pending_changes(self.ann)
        self.assertEqual(len(shown), 4)
        self.assertFalse(leaks(shown, ANSWER, OTHER, OLD))
        one = self.core.get_change(self.ann, int(shown[0]["id"]))
        self.assertFalse(leaks(one, ANSWER, OTHER, OLD))
        self.assertNotIn("answer", one["fields"])
        full = self.core.get_change(self.boss, int(shown[0]["id"]))
        self.assertEqual(full["fields"]["text"], self.texts[0])
        self.assertEqual(full["fields"]["answer"], OLD)
        self.assertIn(OTHER, full["author"])

    def test_a_field_naming_the_own_answer_is_hidden_everywhere(self) -> None:
        self.seed_versions()
        self.seed_cast()
        self.seed_guesses()
        self.seed_changes()
        shown = [self.core.versions(self.ann, self.rid), self.core.get_cast(self.ann, self.rid),
                 self.core.wrong_guesses(self.ann, self.rid), self.core.pending_changes(self.ann, self.rid)]
        self.assertFalse(leaks(shown, ANSWER))

    def test_prompt_export_refuses_text_that_holds_another_riddles_answer(self) -> None:
        self.core.conn.execute("INSERT INTO cast_member (riddle_id, loc) VALUES (?,?)", (self.rid, f"05{OTHER}x"))
        with self.assertRaises(Conflict):
            self.core.prompt_export(self.ann, self.rid)
        self.assertEqual(self.core.prompt_export(self.boss, self.rid)["cast"]["loc"], f"05{OTHER}x")

    def test_one_public_call_reads_the_term_list_once(self) -> None:
        self.seed_versions()
        self.seed_cast()
        self.seed_guesses()
        self.seed_changes()
        calls: list[Any] = [
            lambda: self.core.versions(self.ann, self.rid),
            lambda: self.core.get_cast(self.ann, self.rid),
            lambda: self.core.wrong_guesses(self.ann, self.rid),
            lambda: self.core.pending_changes(self.ann),
            lambda: self.core.get_change(self.ann, 1),
        ]
        for call in calls:
            with mock.patch.object(self.core, "_every_secret_term", wraps=self.core._every_secret_term) as spy:
                call()
                self.assertEqual(spy.call_count, 1)

    def test_a_reader_does_not_read_the_term_list_at_all(self) -> None:
        self.seed_versions()
        with mock.patch.object(self.core, "_every_secret_term") as spy:
            self.core.versions(self.boss, self.rid)
            self.core.pending_changes(self.boss)
            self.assertEqual(spy.call_count, 0)


if __name__ == "__main__":
    unittest.main()
