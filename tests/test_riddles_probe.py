"""Closing the answer-probing paths found in the security review: normalisation, the shared probe budget,
per-principal chat history and redaction of old answers. Every answer here is a made-up fixture."""
import json
import random
import sqlite3
import unittest
from collections.abc import Callable
from unittest import mock

from riddles import db, leak
from riddles.ai import Ai
from riddles.chat import EDIT_RECEIVED, Chat
from riddles.core import MAX_CHECK_CHARS, MESSAGE_HIDDEN, NOT_ACCEPTED, WORD_BUDGET_PER_HOUR, Core
from riddles.db import connect
from riddles.models import Conflict, Forbidden, Invalid, NotFound, Principal, admin, with_scopes
from riddles.vault import Vault

ANSWER = "zzfixtureanswerzz"
ALIAS = "zzaliasfixturezz"
OLD = "zzoldfixtureanswerzz"
PENDING = "zzpendingfixturezz"
LINE = "I hum in the dark and nobody sees my face."
TRICKY = ["ß", "ẞ", "ﬁ", "ﬃ", "İ", "ǆ", "ǅ", "ŉ", "ǰ", "ΐ", "é", "é", "́", "-", " ", "x", "7", "Ⅷ", "ﷺ",
          "한", "日", "ö", "ſ", "ς", "Σ", "​", "\U0001f600", "ǈ", "Ǳ"]
VAULT = Vault.create("a long made-up fixture passphrase")  # scrypt is slow on purpose; derive once

OPEN: list[Core] = []


def tearDownModule() -> None:
    for core in OPEN:
        core.conn.close()


def make_core() -> Core:
    core = Core(connect(":memory:"))
    OPEN.append(core)
    return core


def writer(name: str = "writer") -> Principal:
    return with_scopes(name, ("riddles:read", "riddles:write", "ai:use"))


class Scripted:
    """A fake model: replies in order, keeps every prompt."""

    def __init__(self, *replies: object) -> None:
        self.replies = [r if isinstance(r, str) else json.dumps(r) for r in replies]
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else "{}"


class NormaliseTests(unittest.TestCase):
    def assertAligned(self, text: str) -> None:
        flat, index = leak.normalise(text)
        self.assertEqual(len(flat), len(index), repr(text))
        word_flat, word_index, word = leak._word_map(text)
        self.assertEqual(flat, word_flat, repr(text))
        self.assertEqual((len(word_flat), len(word_flat)), (len(word_index), len(word)), repr(text))
        self.assertTrue(all(0 <= i < len(text) for i in index), repr(text))

    def test_there_is_one_index_entry_per_normalised_character(self) -> None:
        rng = random.Random(7)
        for _ in range(600):
            text = "".join(rng.choice(TRICKY + ["mirror", "a", " "]) for _ in range(rng.randint(0, 14)))
            self.assertAligned(text)
        for ch in TRICKY:
            self.assertAligned(ch)

    def test_nothing_raises_whatever_comes_before_or_after_the_term(self) -> None:
        rng = random.Random(11)
        for _ in range(400):
            head = "".join(rng.choice(TRICKY) for _ in range(rng.randint(0, 6)))
            tail = "".join(rng.choice(TRICKY) for _ in range(rng.randint(0, 6)))
            text = f"{head} mirror {tail} long tail"
            for words in (True, False):
                self.assertNotIn("mirror", leak.redact(text, ["mirror"], words=words).casefold(), repr(text))
            self.assertEqual(len(leak.find_word_hits(text, ["mirror", "ß", "ﬁ"])) >= 1, True)
            leak.find_hits(text, ["mirror", "İ", "ǆ"])

    def test_the_term_is_removed_after_characters_that_fold_to_several(self) -> None:
        self.assertEqual(leak.redact("ßßß mirror and then a long tail", ["mirror"], words=True),
                         "ßßß [hidden] and then a long tail")
        self.assertEqual(leak.redact("ﬁﬁ mirror İİ", ["mirror"]), "ﬁﬁ [hidden] İİ")
        self.assertEqual(leak.find_hits("ßßß mirror", ["mirror"]), [{"start": 4, "end": 10}])

    def test_a_term_written_with_such_characters_matches_its_folded_form(self) -> None:
        self.assertEqual(len(leak.find_word_hits("the strasse waits", ["straße"])), 1)
        self.assertEqual(len(leak.find_word_hits("the fish waits", ["ﬁsh"])), 1)

    def test_check_text_is_counted_even_when_matching_raises(self) -> None:
        core = make_core()
        rid = int(core.create_riddle(admin(), language="en", text=LINE, answer=ANSWER)["id"])
        caller = with_scopes("thread", ("riddles:read",))
        with mock.patch("riddles.core.leak.find_hits", side_effect=IndexError), self.assertRaises(IndexError):
            core.check_text(caller, rid, "ßßß probe")
        row = core.conn.execute("SELECT COUNT(*) AS n FROM leak_check WHERE checked_by = 'thread'").fetchone()
        self.assertEqual(row["n"], 1)


class ProbeBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER,
                                               aliases=[ALIAS], status="approved")["id"])
        self.who = writer()

    def paths(self) -> dict[str, Callable[[Principal, str], object]]:
        """One call per probing path. Each takes the principal and one text."""
        c, rid = self.core, self.rid
        return {
            "check_text": lambda w, t: c.check_text(w, rid, t),
            "update_riddle": lambda w, t: c.update_riddle(w, rid, {"notes": t}, reason=t),
            "set_cast": lambda w, t: c.set_cast(w, rid, {"loc": t}),
            "add_wrong_guess": lambda w, t: c.add_wrong_guess(w, rid, t),
            "propose_change": lambda w, t: c.reject_change(
                w, int(c.propose_change(w, rid, {"notes": t}, t, "ai:x")["id"])),
            "answer_exists": lambda w, t: c.answer_exists(w, t),
            "names_answer": lambda w, t: c.names_answer(w, rid, t),
        }

    def test_every_path_is_limited_to_the_same_hourly_budget(self) -> None:
        for name in self.paths():
            with self.subTest(path=name):
                core = make_core()
                self.core, self.rid = core, int(core.create_riddle(
                    self.boss, language="en", text=LINE, answer=ANSWER, aliases=[ALIAS])["id"])
                who = writer(f"w-{name}")
                call = self.paths()[name]
                for i in range(WORD_BUDGET_PER_HOUR):  # one word a call is one unit a call
                    try:
                        call(who, f"p{i}")
                    except (Conflict, Invalid):
                        self.fail("an ordinary text was refused")
                with self.assertRaises(Forbidden):
                    call(who, "one more")

    def test_success_and_failure_cost_the_same_and_the_budget_is_shared(self) -> None:
        for i in range(WORD_BUDGET_PER_HOUR - 99):  # one unit each
            self.core.check_text(self.who, self.rid, f"p{i}")
        for i in range(33):  # 3 units each: a text that names the answer (refused) and one that does not (accepted)
            text = ANSWER if i % 2 else "x" * len(ANSWER)
            try:
                self.core.update_riddle(self.who, self.rid, {"notes": text}, reason=text)
            except Conflict:
                pass
        with self.assertRaises(Forbidden):  # 101 + 99 units: nothing is left, whichever way the edits went
            self.core.add_wrong_guess(self.who, self.rid, "a")

    def test_the_budget_is_per_principal_name(self) -> None:
        for i in range(WORD_BUDGET_PER_HOUR):
            self.core.check_text(self.who, self.rid, f"p{i}")
        self.core.add_wrong_guess(writer("someone-else"), self.rid, "a clock")

    def test_a_principal_with_answers_read_is_exempt(self) -> None:
        for i in range(WORD_BUDGET_PER_HOUR + 5):
            self.core.update_riddle(self.boss, self.rid, {"notes": f"note {i}"})
            self.core.add_wrong_guess(self.boss, self.rid, f"guess {i}")

    def test_edits_that_compare_nothing_do_not_spend_the_budget(self) -> None:
        for _ in range(WORD_BUDGET_PER_HOUR + 3):
            self.core.update_riddle(self.who, self.rid, {"status": "draft"})
        self.core.add_wrong_guess(self.who, self.rid, "a clock")

    def test_long_texts_are_refused_before_any_comparing(self) -> None:
        long = "a" * (MAX_CHECK_CHARS + 1)
        for name, call in self.paths().items():
            with self.subTest(path=name), self.assertRaises(Invalid):
                call(self.who, long)

    def test_a_refused_edit_is_still_counted(self) -> None:
        with self.assertRaises(Conflict):
            self.core.update_riddle(self.who, self.rid, {"notes": f"it is {ANSWER}"})
        row = self.core.conn.execute("SELECT COUNT(*) AS n FROM leak_check WHERE checked_by = 'writer'").fetchone()
        self.assertEqual(row["n"], 1)

    def test_refusals_do_not_say_the_text_names_the_answer(self) -> None:
        refusals: list[str] = []
        with self.assertRaises(Conflict) as edit:
            self.core.update_riddle(self.who, self.rid, {"notes": f"it is {ANSWER}"})
        refusals.append(str(edit.exception))
        with self.assertRaises(Conflict) as cast:
            self.core.set_cast(self.who, self.rid, {"loc": ANSWER})
        refusals.append(str(cast.exception))
        with self.assertRaises(Conflict) as propose:
            self.core.propose_change(self.who, self.rid, {"text": f"it is {ANSWER}"}, "r", "ai:x")
        refusals.append(str(propose.exception))
        with self.assertRaises(Conflict) as guess:
            self.core.add_wrong_guess(self.who, self.rid, ALIAS)
        refusals.append(str(guess.exception))
        self.assertEqual(set(refusals), {NOT_ACCEPTED})
        self.assertNotIn("answer", NOT_ACCEPTED)

    def test_a_reader_of_answers_still_gets_the_descriptive_message(self) -> None:
        with self.assertRaises(Conflict) as edit:
            self.core.update_riddle(self.boss, self.rid, {"notes": f"it is {ANSWER}"})
        self.assertIn("names the answer", str(edit.exception))

    def test_accepting_a_change_spends_the_budget(self) -> None:
        change = self.core.propose_change(self.boss, self.rid, {"notes": "a calm note"}, "r", "ai:x")
        for i in range(WORD_BUDGET_PER_HOUR):
            self.core.check_text(self.who, self.rid, f"p{i}")
        with self.assertRaises(Forbidden):
            self.core.accept_change(self.who, change["id"])


class ChatProbeTests(unittest.TestCase):
    def make(self, *replies: object) -> tuple[Core, Chat, Scripted, int]:
        core = make_core()
        rid = int(core.create_riddle(admin(), language="en", text=LINE, answer=ANSWER, status="approved")["id"])
        model = Scripted(*replies)
        return core, Chat(core, Ai(core, model, daily_cap=50.0, model_name="fake")), model, rid

    def edit_result(self, text: str) -> str:
        _, chat, model, _ = self.make({"tool": "propose_edit", "args": {"ref": "E01", "text": text}}, {"reply": "ok"})
        chat.send(writer(), "tighten E01")
        return model.prompts[1].split("<result>")[1].split("</result>")[0]

    def test_propose_edit_gives_the_model_one_result_whether_or_not_the_text_names_the_answer(self) -> None:
        clean = self.edit_result("I hum where no one looks.")
        leaky = self.edit_result(f"I hum, {ANSWER}, where no one looks.")
        self.assertEqual(clean, leaky)
        self.assertEqual(clean, EDIT_RECEIVED)
        self.assertNotIn("answer", clean)

    def test_a_refused_edit_stores_nothing(self) -> None:
        core, chat, _, rid = self.make({"tool": "propose_edit", "args": {"ref": "E01", "text": f"is {ANSWER}"}},
                                       {"reply": "ok"})
        out = chat.send(writer(), "tighten E01")
        self.assertEqual(out["changes"], [])
        self.assertEqual(core.pending_changes(admin(), rid), [])

    def test_generate_keeps_a_candidate_whose_answer_is_an_existing_one_for_a_caller_without_answers_read(self) -> None:
        candidate = {"riddles": [{"text": "Doors remember who leaves them open.", "answer": ANSWER}]}
        core, _, _, _ = self.make()
        ai = Ai(core, Scripted(candidate), daily_cap=50.0, model_name="fake")
        self.assertEqual(len(ai.generate(writer(), language="en", count=1)), 1)

    def test_generate_still_drops_a_repeated_answer_for_a_caller_with_answers_read(self) -> None:
        candidate = {"riddles": [{"text": "Doors remember who leaves them open.", "answer": ANSWER}]}
        core, _, _, _ = self.make()
        ai = Ai(core, Scripted(candidate), daily_cap=50.0, model_name="fake")
        self.assertEqual(ai.generate(admin(), language="en", count=1), [])

    def test_the_refusal_of_a_model_line_is_generic_without_answers_read(self) -> None:
        core, _, _, rid = self.make()
        ai = Ai(core, Scripted({"text": f"{ANSWER} hums in the dark.", "reason": "x"}), daily_cap=50.0,
                model_name="fake")
        with self.assertRaises(Conflict) as caught:
            ai.edit(writer(), rid, "tighten")
        self.assertEqual(str(caught.exception), NOT_ACCEPTED)


class ChatHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER, aliases=[ALIAS])
        self.ann = with_scopes("ann", ("riddles:read", "ai:use"))
        self.bob = with_scopes("bob", ("riddles:read", "ai:use"))

    def test_each_principal_sees_only_its_own_sessions_and_messages(self) -> None:
        mine = int(self.core.create_session(self.ann, "ann talk")["id"])
        theirs = int(self.core.create_session(self.bob, "bob talk")["id"])
        self.core.add_message(self.ann, mine, "user", "hello")
        self.core.add_message(self.bob, theirs, "user", "secret plans")
        self.assertEqual([s["title"] for s in self.core.sessions(self.ann)], ["ann talk"])
        self.assertEqual([s["title"] for s in self.core.sessions(self.bob)], ["bob talk"])
        self.assertEqual(self.core.messages(self.ann, theirs), [])
        self.assertEqual([m["content"] for m in self.core.messages(self.ann, mine)], ["hello"])
        with self.assertRaises(NotFound):
            self.core.add_message(self.ann, theirs, "user", "i am not bob")

    def test_a_principal_with_answers_read_sees_every_session(self) -> None:
        a = int(self.core.create_session(self.ann, "ann talk")["id"])
        self.core.create_session(self.bob, "bob talk")
        self.core.add_message(self.ann, a, "user", "hello")
        self.assertEqual(len(self.core.sessions(self.boss)), 2)
        self.assertEqual([m["content"] for m in self.core.messages(self.boss, a)], ["hello"])

    def test_messages_and_titles_are_redacted_on_read_for_a_caller_without_answers_read(self) -> None:
        sid = int(self.core.create_session(self.ann, "talk")["id"])
        self.core.conn.execute("INSERT INTO chat_message (session_id, role, content, created_at) VALUES (?,?,?,?)",
                               (sid, "user", f"is it {ANSWER} or {ALIAS}?", "2026-01-01T00:00:00+00:00"))
        self.core.conn.execute("UPDATE chat_session SET title = ?, decided = 0 WHERE id = ?",
                               (f"old {ANSWER} title", sid))
        shown = json.dumps([self.core.messages(self.ann, sid), self.core.sessions(self.ann)])
        self.assertNotIn(ANSWER, shown)
        self.assertNotIn(ALIAS, shown)
        self.assertNotIn("[hidden]", shown)  # marks would show where a typed word matched
        self.assertEqual(self.core.messages(self.ann, sid)[0]["content"], MESSAGE_HIDDEN)
        self.assertEqual(self.core.sessions(self.ann)[0]["title"], MESSAGE_HIDDEN)
        self.assertIn(ANSWER, self.core.messages(self.boss, sid)[0]["content"])

    def test_the_stored_title_never_holds_a_typed_answer(self) -> None:
        sid = int(self.core.create_session(self.boss, f"is it {ANSWER}?")["id"])
        stored = self.core.conn.execute("SELECT title FROM chat_session WHERE id = ?", (sid,)).fetchone()["title"]
        self.assertNotIn(ANSWER, stored)

    def test_the_title_made_by_chat_holds_no_part_of_an_answer_cut_by_the_40_character_limit(self) -> None:
        model = Scripted({"reply": "ok"})
        chat = Chat(self.core, Ai(self.core, model, daily_cap=50.0, model_name="fake"))
        message = "a" * 33 + f" {ANSWER} and more words"
        out = chat.send(self.boss, message)
        stored = self.core.conn.execute("SELECT title FROM chat_session WHERE id = ?",
                                        (out["session_id"],)).fetchone()["title"]
        self.assertNotIn("zzfix", stored)

    def test_chat_scrubs_the_reply_against_every_riddle_even_with_no_selected_riddle(self) -> None:
        other = int(self.core.create_riddle(self.boss, language="en", text="Another line here.",
                                            answer="zzsecondanswerzz")["id"])
        chat = Chat(self.core, Ai(self.core, Scripted({"reply": "maybe zzsecondanswerzz or zzfixtureanswerzz"}),
                                  daily_cap=50.0, model_name="fake"))
        out = chat.send(self.ann, "what could it be?")
        self.assertNotIn("zzsecondanswerzz", out["reply"])
        self.assertNotIn(ANSWER, out["reply"])
        chat = Chat(self.core, Ai(self.core, Scripted({"reply": "maybe zzfixtureanswerzz"}), daily_cap=50.0,
                                  model_name="fake"))
        self.assertNotIn(ANSWER, chat.send(self.ann, "and now?", riddle_id=other)["reply"])

    def test_chat_cannot_continue_someone_elses_session(self) -> None:
        sid = int(self.core.create_session(self.bob, "bob talk")["id"])
        chat = Chat(self.core, Ai(self.core, Scripted({"reply": "ok"}), daily_cap=50.0, model_name="fake"))
        with self.assertRaises(NotFound):
            chat.send(self.ann, "hi", session_id=sid)

    def test_migration_keeps_existing_sessions_and_leak_checks(self) -> None:
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        conn.execute("PRAGMA foreign_keys = ON")
        for number, script in enumerate(db.MIGRATIONS[:2], start=1):  # a database from before this change
            for statement in script.split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {number}")
        conn.execute("INSERT INTO riddle (code, language, text, created_at, updated_at)"
                     " VALUES ('E01', 'en', 'x', 't', 't')")
        conn.execute("INSERT INTO chat_session (title, created_at) VALUES ('old talk', 't')")
        conn.execute("INSERT INTO leak_check (riddle_id, target, ok, hit_count, checked_by, created_at)"
                     " VALUES (1, 'h', 1, 0, 'w', 't')")
        db.migrate(conn)
        self.assertEqual(conn.execute("SELECT owner FROM chat_session").fetchone()["owner"], "admin")
        self.assertEqual(conn.execute("SELECT checked_by FROM leak_check").fetchone()["checked_by"], "w")
        self.assertEqual(conn.execute("SELECT units FROM leak_check").fetchone()["units"], 1)  # one call, one unit
        conn.execute("INSERT INTO leak_check (riddle_id, target, ok, hit_count, checked_by, created_at)"
                     " VALUES (NULL, 'probe', 1, 0, 'w', 't')")
        self.assertEqual(db.migrate(conn), len(db.MIGRATIONS))


class OldAnswerRedactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.ai = with_scopes("ai", ("riddles:read", "ai:use"))

    def test_an_answer_kept_only_in_the_version_history_is_redacted(self) -> None:
        rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=OLD)["id"])
        self.core.update_riddle(self.boss, rid, {"answer": ANSWER})
        shown = self.core.redact_for_model(self.ai, f"was it {OLD}? or {ANSWER}?")
        self.assertNotIn(OLD, shown)
        self.assertNotIn(ANSWER, shown)

    def test_an_answer_and_an_alias_in_a_pending_change_are_redacted(self) -> None:
        rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER)["id"])
        self.core.propose_change(self.boss, rid, {"answer": PENDING, "aliases": [ALIAS]}, "r", "ai:x")
        shown = self.core.redact_for_model(self.ai, f"{PENDING} and {ALIAS}")
        self.assertNotIn(PENDING, shown)
        self.assertNotIn(ALIAS, shown)

    def test_old_answers_are_redacted_from_chat_history_and_replies_too(self) -> None:
        rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=OLD)["id"])
        self.core.update_riddle(self.boss, rid, {"answer": ANSWER})
        sid = int(self.core.create_session(self.ai, "t")["id"])
        self.core.add_message(self.ai, sid, "user", f"maybe {OLD}")
        self.assertNotIn(OLD, self.core.messages(self.ai, sid)[0]["content"])
        self.assertNotIn(OLD, self.core.scrub_for(self.ai, None, f"maybe {OLD}"))

    def test_words_shorter_than_the_minimum_are_not_taken_from_the_history(self) -> None:
        rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer="ox")["id"])
        self.core.update_riddle(self.boss, rid, {"answer": ANSWER})
        self.assertEqual(self.core.redact_for_model(self.ai, "the ox waits"), "the ox waits")

    def test_history_is_redacted_when_the_answers_are_sealed_in_a_vault(self) -> None:
        rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=OLD)["id"])
        self.core.update_riddle(self.boss, rid, {"answer": ANSWER})
        self.core.propose_change(self.boss, rid, {"answer": PENDING}, "r", "ai:x")
        self.core.enable_vault(self.boss, VAULT)
        shown = self.core.redact_for_model(self.ai, f"{OLD} {PENDING} {ANSWER}")
        for word in (OLD, PENDING, ANSWER):
            self.assertNotIn(word, shown)

    def test_duplicates_are_harmless(self) -> None:
        rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER)["id"])
        self.core.update_riddle(self.boss, rid, {"notes": "n"})
        self.core.update_riddle(self.boss, rid, {"text": "A new line for the riddle."})
        self.assertEqual(self.core.redact_for_model(self.ai, f"x {ANSWER} y"), "x [hidden] y")


if __name__ == "__main__":
    unittest.main()
