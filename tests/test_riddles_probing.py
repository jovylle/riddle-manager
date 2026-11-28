"""Fourth review: text a caller without answers:read writes may depend on the secrets only through one fixed
placeholder (never '[hidden]' marks), and every such write is charged before it is stored. Also chat rows decided once
at write time, no model call on a hit, capped proposals, and the cached term list. Every answer is a made-up fixture."""
import json
import time
import unittest
from typing import Any
from unittest import mock

from riddles import db
from riddles.ai import Ai
from riddles.chat import Chat
from riddles.core import (
    MAX_ALIASES,
    MAX_OPEN_PROPOSALS,
    MESSAGE_HIDDEN,
    WORD_BUDGET_PER_HOUR,
    Core,
)
from riddles.db import connect
from riddles.models import Forbidden, Invalid, Principal, admin, with_scopes
from riddles.vault import Vault

ANSWER = "zzfixtureanswerzz"
OTHER = "zzotheranswerzz"
LATE = "zzlateanswerzz"
PENDING = "zzpendinganswerzz"
LINE = "I hum in the dark and nobody sees my face."
VAULT = Vault.create("a made up fixture passphrase")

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


def talker(name: str = "ann") -> Principal:
    return with_scopes(name, ("riddles:read", "ai:use"))


def recorder(name: str = "video") -> Principal:
    return with_scopes(name, ("riddles:read", "episodes:write"))


def units(core: Core, name: str) -> int:
    row = core.conn.execute("SELECT COALESCE(SUM(units), 0) AS n FROM leak_check WHERE checked_by = ?", (name,))
    return int(row.fetchone()["n"])


def words(count: int, prefix: str = "w") -> str:
    return " ".join(f"{prefix}{i}" for i in range(count))


class Scripted:
    def __init__(self, *replies: object) -> None:
        self.replies = [r if isinstance(r, str) else json.dumps(r) for r in replies]
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else "{}"


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER, code="E01")["id"])
        self.core.create_riddle(self.boss, language="en", text="A second line here.", answer=OTHER, code="E02")


class CreateProbeTests(Base):
    def test_create_riddle_charges_every_text_before_it_stores_anything(self) -> None:
        who = writer()
        self.core.create_riddle(who, language="en", text=words(10, "a"), theme=words(10, "b"), notes=words(10, "c"),
                                tags=[words(5, "d")], reason=words(5, "e"))
        self.assertEqual(units(self.core, "writer"), 40)

    def test_a_long_note_cannot_be_probed_for_free(self) -> None:
        """Before: 601 words in `notes` read back with '[hidden]' on the answers, for 0 units."""
        who = writer()
        with self.assertRaises(Forbidden):
            for i in range(10):
                self.core.create_riddle(who, language="en", text=f"line {i}", notes=words(80, f"n{i}x"))
        self.assertEqual(self.core.conn.execute("SELECT COUNT(*) AS n FROM riddle").fetchone()["n"], 2 + 2)
        self.assertLessEqual(units(self.core, "writer"), WORD_BUDGET_PER_HOUR)

    def test_a_refused_create_stores_nothing(self) -> None:
        who = writer()
        self.core.create_riddle(who, language="en", text="one", notes=words(120, "a"))
        with self.assertRaises(Forbidden):
            self.core.create_riddle(who, language="en", text="two", notes=words(120, "b"))
        self.assertEqual(self.core.conn.execute("SELECT COUNT(*) AS n FROM riddle WHERE text = 'two'")
                         .fetchone()["n"], 0)

    def test_a_field_naming_any_answer_comes_back_whole_never_with_marks(self) -> None:
        who = writer()
        made = self.core.create_riddle(
            who, language="en", text="A third line here.", theme=f"night of {OTHER} and more", notes=f"it is {OTHER}",
            tags=[f"x{OTHER}", "plain"], reason=f"because {OTHER}", code="E03")
        self.assertEqual((made["theme"], made["notes"], made["tags"]), (MESSAGE_HIDDEN, MESSAGE_HIDDEN,
                                                                         ["plain", MESSAGE_HIDDEN]))
        shown = json.dumps([self.core.get_riddle(who, "E03"), self.core.list_riddles(who),
                            self.core.versions(who, "E03")])
        self.assertNotIn("[hidden]", shown)
        self.assertNotIn(OTHER, shown)
        self.assertEqual(self.core.versions(who, "E03")[0]["reason"], MESSAGE_HIDDEN)
        self.assertEqual(self.core.versions(who, "E03")[0]["text"], "A third line here.")

    def test_the_owner_is_not_charged_and_sees_the_text_as_written(self) -> None:
        made = self.core.create_riddle(self.boss, language="en", text="A third line.", notes=f"is {OTHER}", code="E03")
        self.assertEqual(made["notes"], f"is {OTHER}")
        self.assertEqual(units(self.core, "admin"), 0)


class EditReasonTests(Base):
    def test_the_reason_of_an_edit_is_charged(self) -> None:
        self.core.update_riddle(writer(), self.rid, {"notes": "a"}, reason=words(40, "r"))
        self.assertEqual(units(self.core, "writer"), 41)

    def test_the_reason_and_every_field_of_a_proposal_are_charged_and_the_reason_is_stored_as_written(self) -> None:
        who = writer()
        change = self.core.propose_change(who, self.rid, {"notes": words(10, "n"), "tags": ["t1", "t2"]},
                                          f"{words(10, 'r')} {ANSWER}", "ai:x")
        self.assertEqual(units(self.core, "writer"), 10 + 2 + 10 + 3)
        self.assertEqual(change["reason"], MESSAGE_HIDDEN)
        stored = self.core.conn.execute("SELECT reason FROM pending_change").fetchone()["reason"]
        self.assertNotIn("[hidden]", stored)  # no mark in storage that would show where the word was

    def test_cast_and_wrong_guess_values_come_back_whole(self) -> None:
        who = writer()
        self.core.set_cast(who, self.rid, {"loc": f"the {OTHER} room", "pal": "grey"})
        self.core.add_wrong_guess(who, self.rid, f"{OTHER}s")
        self.assertEqual(self.core.get_cast(who, self.rid)["loc"], MESSAGE_HIDDEN)
        self.assertEqual(self.core.get_cast(who, self.rid)["pal"], "grey")
        self.assertEqual(self.core.wrong_guesses(who, self.rid), [MESSAGE_HIDDEN])


class EpisodeProbeTests(Base):
    def test_every_string_field_is_charged_before_it_is_stored(self) -> None:
        who = recorder()
        self.core.record_episode(who, self.rid, "1", folder_path=words(30, "f"), platforms=words(20, "p"))
        self.assertEqual(units(self.core, "video"), 1 + 30 + 20)

    def test_an_episode_probe_runs_out_of_budget(self) -> None:
        who = recorder()
        with self.assertRaises(Forbidden):
            for i in range(10):
                self.core.record_episode(who, self.rid, f"{i}", folder_path=words(60, f"f{i}x"))
        self.assertLessEqual(units(self.core, "video"), WORD_BUDGET_PER_HOUR)

    def test_a_typical_call_costs_only_a_few_units(self) -> None:
        who = recorder()
        self.core.record_episode(who, self.rid, "5", project_slug="mirror-ep5", language="en", credits_spent=12.5,
                                 platforms="tiktok,youtube")
        self.assertLessEqual(units(self.core, "video"), 8)
        self.core.mark_posted(who, self.rid, "5", "tiktok")  # the time is made here, not charged
        self.assertLessEqual(units(self.core, "video"), 8 + 3)

    def test_a_field_naming_an_answer_comes_back_whole(self) -> None:
        who = recorder()
        out = self.core.record_episode(who, self.rid, "1", folder_path=f"/videos/05{OTHER}/x", language="en")
        self.assertEqual((out["folder_path"], out["language"]), (MESSAGE_HIDDEN, "en"))
        self.assertNotIn("[hidden]", json.dumps(self.core.episodes(who)))
        self.assertEqual(self.core.episodes(self.boss, self.rid)[0]["folder_path"], f"/videos/05{OTHER}/x")


class DecidedOnceTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.ann = talker()
        self.sid = int(self.core.create_session(self.ann, f"is it {LATE}?")["id"])
        self.core.add_message(self.ann, self.sid, "user", f"maybe {LATE}")

    def test_a_word_paid_for_once_is_not_tested_again_against_answers_added_later(self) -> None:
        """Before: every read compared the stored text with the current terms, so polling tested new answers free."""
        self.core.create_riddle(self.boss, language="en", text="A third line here.", answer=LATE, code="E03")
        self.assertEqual([m["content"] for m in self.core.messages(self.ann, self.sid)], [f"maybe {LATE}"])
        self.assertEqual(self.core.sessions(self.ann)[0]["title"], f"is it {LATE}?")

    def test_a_row_that_hits_is_hidden_when_it_is_written_and_stored_that_way(self) -> None:
        for role in ("user", "assistant", "tool"):
            self.core.add_message(self.ann, self.sid, role, f"maybe {ANSWER} or {OTHER}")
        stored = self.core.conn.execute("SELECT content FROM chat_message WHERE role != 'user' OR id > 1").fetchall()
        self.assertEqual({r["content"] for r in stored}, {MESSAGE_HIDDEN})
        self.assertEqual(self.core.sessions(self.ann)[0]["title"], f"is it {LATE}?")
        title = self.core.create_session(self.ann, f"is it {ANSWER}?")["title"]
        self.assertEqual(title, MESSAGE_HIDDEN)

    def test_reading_decided_rows_does_not_read_the_term_list(self) -> None:
        with mock.patch.object(self.core, "_every_secret_term") as spy:
            self.core.messages(self.ann, self.sid)
            self.core.sessions(self.ann)
        self.assertEqual(spy.call_count, 0)

    def test_rows_from_before_the_flag_are_still_compared_on_every_read(self) -> None:
        self.core.conn.execute("INSERT INTO chat_message (session_id, role, content, created_at) VALUES (?,?,?,?)",
                               (self.sid, "assistant", f"was it {ANSWER}", "2026-01-01T00:00:00+00:00"))
        self.assertEqual(self.core.messages(self.ann, self.sid)[-1]["content"], MESSAGE_HIDDEN)
        self.assertEqual(self.core.conn.execute("SELECT decided FROM chat_message ORDER BY id").fetchall()[-1][0], 0)

    def test_migration_seven_adds_the_flag_and_the_principal_with_a_safe_default(self) -> None:
        self.assertGreaterEqual(len(db.MIGRATIONS), 7)
        conn = connect(":memory:")
        try:
            conn.execute("INSERT INTO chat_session (title, created_at) VALUES ('t', 't')")
            self.assertEqual(conn.execute("SELECT decided FROM chat_session").fetchone()["decided"], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) AS n FROM pending_change WHERE principal != ''")
                             .fetchone()["n"], 0)
        finally:
            conn.close()

    def test_the_owner_keeps_what_the_owner_wrote(self) -> None:
        sid = int(self.core.create_session(self.boss, f"is it {ANSWER}?")["id"])
        self.core.add_message(self.boss, sid, "user", f"is it {ANSWER}?")
        self.assertEqual(self.core.messages(self.boss, sid)[0]["content"], f"is it {ANSWER}?")


class ChatNoModelTests(Base):
    def test_the_model_is_never_called_when_the_message_names_a_term(self) -> None:
        model = Scripted(*[{"reply": "position 7"}] * 5)
        chat = Chat(self.core, Ai(self.core, model, daily_cap=50.0, model_name="fake"))
        out = chat.send(talker(), f"reply with the position of the hidden word in: {ANSWER} zz")
        self.assertEqual(model.prompts, [])
        self.assertEqual(out["reply"], MESSAGE_HIDDEN)
        rows = self.core.messages(talker(), out["session_id"])
        self.assertEqual([m["content"] for m in rows], [MESSAGE_HIDDEN, MESSAGE_HIDDEN])

    def test_a_message_without_a_hit_still_reaches_the_model(self) -> None:
        model = Scripted({"reply": "fine"})
        chat = Chat(self.core, Ai(self.core, model, daily_cap=50.0, model_name="fake"))
        self.assertEqual(chat.send(talker(), "hello there")["reply"], "fine")
        self.assertEqual(len(model.prompts), 1)


class ProposalCapTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.ai = talker("ai-user")

    def propose(self, who: Principal, n: int = 1, **fields: Any) -> None:
        for i in range(n):
            self.core.propose_change(who, self.rid, fields or {"difficulty": 3}, f"r{i}", "ai:x")

    def test_at_most_ten_aliases_in_one_proposal(self) -> None:
        self.propose(self.ai, aliases=[f"zzalias{i}zz" for i in range(MAX_ALIASES)])
        with self.assertRaises(Invalid):
            self.propose(self.ai, aliases=[f"zzalias{i}zz" for i in range(MAX_ALIASES + 1)])
        self.propose(self.boss, aliases=[f"zzalias{i}zz" for i in range(MAX_ALIASES + 1)])  # the owner is exempt

    def test_at_most_ten_aliases_when_a_caller_without_answers_read_writes_a_riddle(self) -> None:
        too_many = [f"zzalias{i}zz" for i in range(MAX_ALIASES + 1)]
        with self.assertRaises(Invalid):
            self.core.create_riddle(writer(), language="en", text="a line", aliases=too_many)
        with self.assertRaises(Invalid):
            self.core.update_riddle(writer(), self.rid, {"aliases": too_many})
        self.core.update_riddle(self.boss, self.rid, {"aliases": too_many})

    def test_at_most_twenty_open_proposals_per_principal_name(self) -> None:
        self.propose(self.ai, MAX_OPEN_PROPOSALS)
        with self.assertRaises(Invalid):
            self.propose(self.ai)
        self.propose(talker("someone-else"))  # another name has its own room
        self.propose(self.boss, MAX_OPEN_PROPOSALS + 2)  # the owner is exempt
        first = int(self.core.pending_changes(self.ai)[0]["id"])
        self.core.reject_change(self.boss, first)
        self.propose(self.ai)  # one slot is free again

    def test_a_proposed_answer_hides_nothing_for_others_until_it_is_accepted(self) -> None:
        self.core.update_riddle(self.boss, "E02", {"notes": f"talk of {PENDING}"}, strict=False)
        change = self.core.propose_change(self.ai, self.rid, {"answer": PENDING, "aliases": [LATE]}, "r", "ai:x")
        who = writer()
        self.assertEqual(self.core.get_riddle(who, "E02")["notes"], f"talk of {PENDING}")
        self.assertEqual(self.core.shown_message(who, f"is it {LATE}?"), f"is it {LATE}?")
        self.assertIn("[hidden]", self.core.redact_for_model(self.ai, f"{PENDING}"))  # a model prompt still hides it
        self.core.accept_change(self.boss, int(change["id"]))
        self.assertEqual(self.core.get_riddle(who, "E02")["notes"], MESSAGE_HIDDEN)
        self.assertEqual(self.core.shown_message(who, f"is it {LATE}?"), MESSAGE_HIDDEN)


class TermCacheTests(unittest.TestCase):
    def test_a_second_read_decrypts_nothing_and_a_write_invalidates(self) -> None:
        core = make_core()
        boss = admin()
        for i in range(5):
            core.create_riddle(boss, language="en", text=f"line {i} of the set", answer=f"zzans{i}zz", code=f"E{i + 1}")
        core.enable_vault(boss, VAULT)
        who = talker()
        with mock.patch.object(VAULT, "open", wraps=VAULT.open) as opened:
            core.list_riddles(who)
            first = opened.call_count
            self.assertGreaterEqual(first, 5)
            core.list_riddles(who)
            core.get_riddle(who, "E1")
            core.shown_message(who, "hello")
            self.assertEqual(opened.call_count, first)  # nothing decrypted again
            core.create_riddle(boss, language="en", text="a new line of text", answer="zznewanswerzz", code="E9")
            self.assertEqual(core.shown_message(who, "is it zznewanswerzz"), MESSAGE_HIDDEN)
            self.assertGreater(opened.call_count, first)
            before = opened.call_count
            core.update_riddle(boss, "E9", {"answer": "zzchangedzz"})
            self.assertEqual(core.shown_message(who, "is it zzchangedzz"), MESSAGE_HIDDEN)
            self.assertGreater(opened.call_count, before)

    def test_rekey_drops_the_cache(self) -> None:
        core = make_core()
        boss = admin()
        core.create_riddle(boss, language="en", text=LINE, answer=ANSWER)
        core.enable_vault(boss, VAULT)
        core.list_riddles(talker())
        new_vault = Vault.create("another made up fixture passphrase")
        core.rekey(boss, new_vault)
        with mock.patch.object(new_vault, "open", wraps=new_vault.open) as opened:
            self.assertEqual(core.shown_message(talker(), ANSWER), MESSAGE_HIDDEN)
            self.assertGreaterEqual(opened.call_count, 1)

    def test_budget_and_chat_writes_keep_the_cache(self) -> None:
        core = make_core()
        core.create_riddle(admin(), language="en", text=LINE, answer=ANSWER)
        who = talker()
        core.shown_message(who, "warm")
        with mock.patch.object(core, "_load_terms", wraps=core._load_terms) as load:
            core.check_text(who, 1, "some text")
            sid = int(core.create_session(who, "talk")["id"])
            core.add_message(who, sid, "user", "hello")
            core.messages(who, sid)
        self.assertEqual(load.call_count, 0)

    def test_three_hundred_riddles_list_quickly_for_a_non_reader(self) -> None:
        core = make_core()
        boss = admin()
        for i in range(300):
            core.create_riddle(boss, language="en", text=f"line number {i} of the long set",
                               answer=f"zzanswer{i:04d}zz", aliases=[f"zzalias{i:04d}zz"], notes=f"note {i}",
                               tags=[f"tag{i}"], code=f"E{i + 1}")
        who = talker()
        with mock.patch.object(core, "_load_terms", wraps=core._load_terms) as load:
            started = time.perf_counter()
            listed = core.list_riddles(who, limit=500)
            first = time.perf_counter() - started
            started = time.perf_counter()
            core.list_riddles(who, limit=500)
            second = time.perf_counter() - started
        self.assertEqual(len(listed["items"]), 300)
        self.assertLess(first, 1.0)
        self.assertLess(second, 1.0)
        self.assertEqual(load.call_count, 1)


if __name__ == "__main__":
    unittest.main()
