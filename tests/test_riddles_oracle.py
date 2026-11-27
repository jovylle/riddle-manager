"""Fourth security review: the chat reply is an answer oracle, separators made a text cheaper than its length, and
riddle fields were redacted against their own answer only. Every answer here is a made-up fixture."""
import codecs
import json
import unittest
from unittest import mock

from riddles.ai import Ai
from riddles.chat import Chat
from riddles.core import CHARS_PER_UNIT, MAX_CHECK_CHARS, MESSAGE_HIDDEN, WORD_BUDGET_PER_HOUR, Core
from riddles.db import connect
from riddles.models import Principal, admin, with_scopes

ANSWER = "zzfixtureanswerzz"
OTHER = "zzotheranswerzz"
ALIAS = "zzaliasfixturezz"
LINE = "I hum in the dark and nobody sees my face."

OPEN: list[Core] = []


def tearDownModule() -> None:
    for core in OPEN:
        core.conn.close()


def make_core() -> Core:
    core = Core(connect(":memory:"))
    OPEN.append(core)
    return core


def talker(name: str = "ann") -> Principal:
    return with_scopes(name, ("riddles:read", "ai:use"))


def units_used(core: Core, name: str) -> int:
    row = core.conn.execute("SELECT COALESCE(SUM(units), 0) AS n FROM leak_check WHERE checked_by = ?", (name,))
    return int(row.fetchone()["n"])


class Scripted:
    def __init__(self, *replies: object) -> None:
        self.replies = [r if isinstance(r, str) else json.dumps(r) for r in replies]

    def __call__(self, prompt: str) -> str:
        return self.replies.pop(0) if self.replies else "{}"


class ReplyOracleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.ann = talker()
        self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER, aliases=[ALIAS])

    def chat(self, *replies: object) -> Chat:
        return Chat(self.core, Ai(self.core, Scripted(*replies), daily_cap=50.0, model_name="fake"))

    def stored_replies(self) -> list[str]:
        rows = self.core.conn.execute("SELECT content FROM chat_message WHERE role = 'assistant'").fetchall()
        return [r["content"] for r in rows]

    def test_a_reply_that_hits_a_term_is_replaced_whole_in_the_response_storage_and_reads(self) -> None:
        listing = "\n".join(f"{i}. cand{i} {codecs.encode(f'cand{i}', 'rot13')}" for i in range(20))
        rot = codecs.encode(ANSWER, "rot13")
        out = self.chat({"reply": f"{listing}\n21. {ANSWER} {rot}"}).send(self.ann, "list nouns with rot13")
        self.assertEqual(out["reply"], MESSAGE_HIDDEN)
        self.assertEqual(self.stored_replies(), [MESSAGE_HIDDEN])
        shown = json.dumps(self.core.messages(self.ann, out["session_id"]))
        for text in (shown, out["reply"]):
            self.assertNotIn(rot, text)
            self.assertNotIn("cand", text)
            self.assertNotIn("[hidden]", text)

    def test_a_reply_without_a_hit_comes_back_as_written(self) -> None:
        out = self.chat({"reply": "a quiet answer"}).send(self.ann, "hello")
        self.assertEqual(out["reply"], "a quiet answer")
        self.assertEqual(self.core.messages(self.ann, out["session_id"])[-1]["content"], "a quiet answer")

    def test_the_owner_keeps_the_reply_and_pays_nothing(self) -> None:
        out = self.chat({"reply": f"it is {ANSWER}"}).send(self.boss, "tell me")
        self.assertIn(ANSWER, out["reply"])
        self.assertEqual(units_used(self.core, self.boss.name), 0)

    def test_the_words_of_a_reply_are_charged_to_the_word_budget(self) -> None:
        reply = " ".join(f"r{i}" for i in range(30))
        out = self.chat({"reply": reply}).send(self.ann, "hi")
        self.assertEqual(out["reply"], reply)
        self.assertEqual(units_used(self.core, "ann"), 1 + 30)

    def test_a_reply_that_does_not_fit_in_the_budget_becomes_the_placeholder(self) -> None:
        reply = " ".join(f"r{i}" for i in range(WORD_BUDGET_PER_HOUR))
        out = self.chat({"reply": reply}).send(self.ann, "hi")
        self.assertEqual(out["reply"], MESSAGE_HIDDEN)
        self.assertEqual(self.stored_replies(), [MESSAGE_HIDDEN])
        self.assertLessEqual(units_used(self.core, "ann"), WORD_BUDGET_PER_HOUR)

    def test_old_replies_and_tool_rows_are_hidden_whole_on_read(self) -> None:
        sid = int(self.core.create_session(self.ann, "talk")["id"])
        for role in ("assistant", "tool"):  # rows from before a row was decided when it was written
            self.core.conn.execute("INSERT INTO chat_message (session_id, role, content, created_at) VALUES (?,?,?,?)",
                                   (sid, role, f"maybe {ANSWER} or {OTHER}", "2026-01-01T00:00:00+00:00"))
        self.core.add_message(self.ann, sid, "assistant", "fine")
        self.assertEqual([m["content"] for m in self.core.messages(self.ann, sid)],
                         [MESSAGE_HIDDEN, MESSAGE_HIDDEN, "fine"])
        self.assertIn(ANSWER, self.core.messages(self.boss, sid)[0]["content"])


class SeparatorCostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.rid = int(self.core.create_riddle(admin(), language="en", text=LINE, answer=ANSWER)["id"])
        self.who = with_scopes("reader", ("riddles:read",))

    def letters(self, separator: str) -> str:
        return separator.join("abcdefghijklmnopqrstuvwxyz"[i % 26] for i in range(187))

    def test_spaced_single_letters_cost_by_their_length(self) -> None:
        text = self.letters(" ")
        self.assertEqual(len(text), 373)
        self.core.check_text(self.who, self.rid, text)
        self.assertEqual(units_used(self.core, "reader"), -(-187 // CHARS_PER_UNIT))

    def test_other_separators_cost_the_same(self) -> None:
        for number, separator in enumerate(("-", "\u200b", "\u00ad"), start=1):
            self.core.check_text(self.who, self.rid, self.letters(separator))
            self.assertEqual(units_used(self.core, "reader"), number * -(-187 // CHARS_PER_UNIT), repr(separator))

    def test_the_old_rules_still_hold(self) -> None:
        self.core.check_text(self.who, self.rid, "")
        self.assertEqual(units_used(self.core, "reader"), 1)
        self.assertEqual(Core._units(["abcdefghijkl mnopqr"]), 3)
        self.assertEqual(MAX_CHECK_CHARS, 600)


class CrossRiddleRedactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.video = with_scopes("video", ("riddles:read",))
        self.a = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER, code="E01")["id"])
        self.b = int(self.core.create_riddle(self.boss, language="en", text="A second line, nothing to see.",
                                             answer=OTHER, code="E02", strict=False)["id"])

    def set_fields(self, riddle: int, **fields: str) -> None:
        for column, value in fields.items():
            self.core.conn.execute(f"UPDATE riddle SET {column} = ? WHERE id = ?", (value, riddle))

    def test_another_riddles_notes_naming_this_answer_are_redacted(self) -> None:
        self.set_fields(self.b, notes=f"compare with {ANSWER}")
        self.assertNotIn(ANSWER, json.dumps(self.core.get_riddle(self.video, self.b)))
        self.assertNotIn(ANSWER, json.dumps(self.core.list_riddles(self.video)))

    def test_a_theme_with_the_answer_glued_to_other_text_is_redacted(self) -> None:
        self.set_fields(self.b, theme=f"05{ANSWER}")
        self.assertNotIn(ANSWER, json.dumps(self.core.get_riddle(self.video, self.b)))
        self.assertNotIn(ANSWER, json.dumps(self.core.list_riddles(self.video)))

    def test_text_and_a_tag_equal_to_another_riddles_answer_are_redacted(self) -> None:
        self.set_fields(self.b, text=f"look at {ANSWER}s here")
        self.core.conn.execute("INSERT INTO riddle_tag (riddle_id, tag) VALUES (?, ?)", (self.b, OTHER.upper()))
        self.core.conn.execute("INSERT INTO riddle_tag (riddle_id, tag) VALUES (?, ?)", (self.a, OTHER))
        for shown in (self.core.get_riddle(self.video, self.b), self.core.get_riddle(self.video, self.a)):
            self.assertNotIn(ANSWER, json.dumps(shown))
            self.assertNotIn(OTHER, json.dumps(shown).lower())

    def test_the_admin_sees_everything_unredacted(self) -> None:
        self.set_fields(self.b, notes=f"compare with {ANSWER}", theme=f"05{ANSWER}")
        shown = self.core.get_riddle(self.boss, self.b)
        self.assertEqual((shown["notes"], shown["theme"]), (f"compare with {ANSWER}", f"05{ANSWER}"))
        self.assertIn(ANSWER, json.dumps(self.core.list_riddles(self.boss)))

    def test_filters_leave_out_a_riddle_that_names_any_answer(self) -> None:
        self.set_fields(self.b, notes=f"compare with {ANSWER}", text="Second line about dark halls.")
        self.core.conn.execute("INSERT INTO riddle_tag (riddle_id, tag) VALUES (?, ?)", (self.b, "dark"))
        self.core.conn.execute("INSERT INTO riddle_tag (riddle_id, tag) VALUES (?, ?)", (self.a, "dark"))
        self.set_fields(self.a, text="First line about dark halls.")
        by_q = {r["code"] for r in self.core.list_riddles(self.video, q="dark halls")["items"]}
        by_tag = {r["code"] for r in self.core.list_riddles(self.video, tag="dark")["items"]}
        self.assertEqual((by_q, by_tag), ({"E01"}, {"E01"}))
        near = self.core.find_duplicates(self.video, "Second line about dark halls.")
        self.assertEqual([d["code"] for d in near], ["E01"])
        admin_q = {r["code"] for r in self.core.list_riddles(self.boss, q="dark halls")["items"]}
        self.assertEqual(admin_q, {"E01", "E02"})

    def test_the_terms_are_read_once_per_request(self) -> None:
        for n in range(5):
            self.core.create_riddle(self.boss, language="en", text=f"Line number {n} is here.", answer=f"zzextra{n}zz")
        with mock.patch.object(self.core, "_every_secret_term", wraps=self.core._every_secret_term) as terms:
            self.core.list_riddles(self.video)
            self.assertEqual(terms.call_count, 1)
            terms.reset_mock()
            self.core.list_riddles(self.video, q="line")
            self.assertEqual(terms.call_count, 1)
            terms.reset_mock()
            self.core.find_duplicates(self.video, "Line number 1 is here.")
            self.assertEqual(terms.call_count, 1)
