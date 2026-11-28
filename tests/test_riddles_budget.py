"""Third security review: one call can test many guesses, so the probe budget counts words, not calls. Also the chat
message probe, the raw-text filters, episode strings, model output filters and the AI cap estimate.
Every answer here is a made-up fixture."""
import json
import unittest
from typing import Any
from unittest import mock

from riddles import leak
from riddles.ai import Ai
from riddles.chat import Chat
from riddles.core import (
    CHARS_PER_UNIT,
    MAX_CHAT_CHARS,
    MAX_CHECK_CHARS,
    MESSAGE_HIDDEN,
    WORD_BUDGET_PER_HOUR,
    Core,
)
from riddles.db import connect
from riddles.models import Forbidden, Invalid, Principal, admin, with_scopes

ANSWER = "zzfixtureanswerzz"
ALIAS = "zzaliasfixturezz"
OTHER = "zzotheranswerzz"
LINE = "I hum in the dark and nobody sees my face."

OPEN: list[Core] = []


def tearDownModule() -> None:
    for core in OPEN:
        core.conn.close()


def make_core() -> Core:
    core = Core(connect(":memory:"))
    OPEN.append(core)
    return core


def reader(name: str = "reader") -> Principal:
    return with_scopes(name, ("riddles:read",))


def writer(name: str = "writer") -> Principal:
    return with_scopes(name, ("riddles:read", "riddles:write", "ai:use"))


def talker(name: str = "ann") -> Principal:
    return with_scopes(name, ("riddles:read", "ai:use"))


def units_used(core: Core, name: str) -> int:
    row = core.conn.execute("SELECT COALESCE(SUM(units), 0) AS n FROM leak_check WHERE checked_by = ?", (name,))
    return int(row.fetchone()["n"])


def words_text(count: int, prefix: str = "w") -> str:
    """`count` distinct one-unit words."""
    return " ".join(f"{prefix}{i}" for i in range(count))


class Scripted:
    """A fake model: replies in order, keeps every prompt."""

    def __init__(self, *replies: object) -> None:
        self.replies = [r if isinstance(r, str) else json.dumps(r) for r in replies]
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else "{}"


class WordBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.rid = int(self.core.create_riddle(admin(), language="en", text=LINE, answer=ANSWER,
                                               aliases=[ALIAS])["id"])
        self.who = reader()

    def test_the_words_of_a_text(self) -> None:
        self.assertEqual(leak.words("Mir-ror, ÉCHO!"), ["mir", "ror", "echo"])
        self.assertEqual(leak.words("!!! ..."), [])

    def test_the_limits(self) -> None:
        self.assertEqual((WORD_BUDGET_PER_HOUR, MAX_CHECK_CHARS, MAX_CHAT_CHARS), (200, 600, 2000))

    def test_a_call_costs_its_distinct_words_and_never_less_than_one(self) -> None:
        self.core.check_text(self.who, self.rid, "alpha beta")  # two distinct words, ten letters
        self.assertEqual(units_used(self.core, "reader"), 2)
        self.core.check_text(self.who, self.rid, "!!! ...")  # no letters
        self.core.check_text(self.who, self.rid, "")
        self.assertEqual(units_used(self.core, "reader"), 4)
        self.assertEqual(Core._units(["alpha beta ALPHA, beta!"]), 3)  # the repeats add length: 18 letters

    def test_glued_words_cost_by_length_so_gluing_saves_nothing(self) -> None:
        glued = "a" * (CHARS_PER_UNIT * 20)
        self.core.check_text(self.who, self.rid, glued)
        self.assertEqual(units_used(self.core, "reader"), 20)

    def test_a_probe_of_many_guesses_in_one_call_is_refused_the_second_time(self) -> None:
        """Before: one call was one probe, so 40 calls of 120 words tested 4,800 guesses an hour."""
        probe = words_text(120)
        self.assertLessEqual(len(probe), MAX_CHECK_CHARS)
        self.core.check_text(self.who, self.rid, probe)
        self.assertEqual(units_used(self.core, "reader"), 120)
        with self.assertRaises(Forbidden):
            self.core.check_text(self.who, self.rid, words_text(120, "x"))

    def test_a_call_over_what_is_left_compares_nothing_and_charges_at_most_what_is_left(self) -> None:
        for i in range(WORD_BUDGET_PER_HOUR - 5):
            self.core.check_text(self.who, self.rid, f"p{i}")
        with mock.patch("riddles.core.leak.find_hits", side_effect=AssertionError("compared")):
            with self.assertRaises(Forbidden):
                self.core.check_text(self.who, self.rid, words_text(10))
        self.assertEqual(units_used(self.core, "reader"), WORD_BUDGET_PER_HOUR)

    def test_a_text_over_the_cap_is_invalid_and_costs_nothing(self) -> None:
        with self.assertRaises(Invalid):
            self.core.check_text(self.who, self.rid, "a " * (MAX_CHECK_CHARS // 2 + 1))
        with self.assertRaises(Invalid):
            self.core.update_riddle(writer(), self.rid, {"notes": "a" * (MAX_CHECK_CHARS + 1)})
        self.assertEqual(units_used(self.core, "reader"), 0)
        self.assertEqual(units_used(self.core, "writer"), 0)

    def test_every_comparing_path_is_charged_by_word(self) -> None:
        who = writer()
        self.core.update_riddle(who, self.rid, {"notes": "one two three"}, reason="one")
        self.core.set_cast(who, self.rid, {"loc": "four five", "pal": "four"})
        self.core.add_wrong_guess(who, self.rid, "six seven")
        self.core.propose_change(who, self.rid, {"notes": "eight"}, "nine ten", "ai:x")
        self.core.names_answer(who, self.rid, "eleven")
        self.core.answer_exists(who, "twelve")
        self.assertEqual(units_used(self.core, "writer"), 3 + 2 + 2 + 3 + 1 + 1)

    def test_an_owner_is_not_charged(self) -> None:
        self.core.check_text(admin(), self.rid, words_text(100))
        self.core.update_riddle(admin(), self.rid, {"notes": words_text(100)})
        self.assertEqual(units_used(self.core, "admin"), 1)  # only check_text's own log row


class ChatProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.core.create_riddle(admin(), language="en", text=LINE, answer=ANSWER, aliases=[ALIAS], status="approved")
        self.core.create_riddle(admin(), language="en", text="Another line here.", answer=OTHER)
        self.model = Scripted(*[{"reply": "ok"}] * 20)
        self.chat = Chat(self.core, Ai(self.core, self.model, daily_cap=50.0, model_name="fake"))
        self.ann = talker()

    def shown(self, session_id: int) -> str:
        return json.dumps([self.core.messages(self.ann, session_id), self.core.sessions(self.ann)])

    def test_a_message_over_the_cap_is_invalid(self) -> None:
        with self.assertRaises(Invalid):
            self.chat.send(self.ann, "a" * (MAX_CHAT_CHARS + 1))
        self.assertEqual(self.core.sessions(self.ann), [])

    def test_a_message_of_many_candidates_costs_by_word_and_is_refused_before_it_is_stored(self) -> None:
        message = words_text(250) + f" {ANSWER}"
        self.assertLessEqual(len(message), MAX_CHAT_CHARS)
        with self.assertRaises(Forbidden):
            self.chat.send(self.ann, message)
        self.assertEqual(self.core.conn.execute("SELECT COUNT(*) AS n FROM chat_message").fetchone()["n"], 0)
        self.assertEqual(self.core.conn.execute("SELECT COUNT(*) AS n FROM chat_session").fetchone()["n"], 0)
        self.assertEqual(self.model.prompts, [])

    def test_every_protected_hit_shows_the_same_placeholder_and_no_marks(self) -> None:
        candidates = " ".join(f"cand{i}" for i in range(25))
        views = []
        for secret in (ANSWER, ALIAS, f"pre{ANSWER}", OTHER.upper(), f"05{ALIAS}"):
            out = self.chat.send(self.ann, f"{candidates} {secret} tail")
            views.append(json.loads(self.shown(out["session_id"]))[0][0]["content"])
        self.assertEqual(set(views), {MESSAGE_HIDDEN})
        everything = json.dumps([self.core.messages(self.ann, s["id"]) for s in self.core.sessions(self.ann)])
        titles = json.dumps(self.core.sessions(self.ann))
        for text in (everything, titles):
            self.assertNotIn("[hidden]", text)
            self.assertNotIn("cand", text)
        self.assertEqual({s["title"] for s in self.core.sessions(self.ann)}, {MESSAGE_HIDDEN})

    def test_nothing_the_caller_typed_is_stored_with_an_answer_in_it(self) -> None:
        self.chat.send(self.ann, f"is it {ANSWER}?")
        stored = self.core.conn.execute("SELECT content FROM chat_message WHERE role = 'user'").fetchone()["content"]
        self.assertEqual(stored, MESSAGE_HIDDEN)

    def test_the_model_is_not_called_when_the_message_hit_a_term(self) -> None:
        out = self.chat.send(self.ann, f"is it {ANSWER}?")
        self.assertEqual(self.model.prompts, [])  # a model that saw '[hidden]' could say where the match was
        self.assertEqual(out["reply"], MESSAGE_HIDDEN)
        self.assertEqual(out["changes"], [])
        stored = self.core.conn.execute("SELECT role, content FROM chat_message ORDER BY id").fetchall()
        self.assertEqual([(r["role"], r["content"]) for r in stored],
                         [("user", MESSAGE_HIDDEN), ("assistant", MESSAGE_HIDDEN)])

    def test_a_probe_cannot_hide_behind_a_used_up_ai_cap(self) -> None:
        chat = Chat(self.core, Ai(self.core, self.model, daily_cap=0.0, model_name="fake"))
        out = chat.send(self.ann, f"is it {ANSWER}?")  # hit: no model call at all, so the cap makes no difference
        self.assertEqual(out["reply"], MESSAGE_HIDDEN)
        with self.assertRaises(Forbidden):
            chat.send(self.ann, "a quiet question")  # a miss needs the model, and the cap stops it
        self.assertNotIn("[hidden]", self.shown(self.core.sessions(self.ann)[0]["id"]))

    def test_a_message_without_a_hit_is_stored_as_typed_and_the_owner_keeps_the_old_behaviour(self) -> None:
        out = self.chat.send(self.ann, "a quiet question")
        self.assertEqual(self.core.messages(self.ann, out["session_id"])[0]["content"], "a quiet question")
        boss = admin()
        owner_out = self.chat.send(boss, f"is it {ANSWER}?")
        self.assertEqual(self.core.messages(boss, owner_out["session_id"])[0]["content"], f"is it {ANSWER}?")
        self.assertEqual(self.core.sessions(boss)[0]["title"], "is it [hidden]?")


class RawTextFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        # Old data kept the answer in the tags, the line and the theme.
        self.tagged = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER, tags=[ANSWER],
                                                  strict=False, code="E01")["id"])
        self.named = int(self.core.create_riddle(self.boss, language="en", text=f"The {ANSWER} waits and hums low.",
                                                 answer=ANSWER, strict=False, code="E02")["id"])
        self.clean = int(self.core.create_riddle(self.boss, language="en", text="A quiet well hums at night.",
                                                 answer=OTHER, tags=["well"], code="E03")["id"])
        self.who = reader()

    def codes(self, who: Principal, **kw: Any) -> list[str]:
        return [r["code"] for r in self.core.list_riddles(who, **kw)["items"]]

    def test_a_tag_probe_finds_nothing_for_a_caller_without_answers_read(self) -> None:
        self.assertEqual(self.codes(self.who, tag=ANSWER), [])
        self.assertEqual(self.codes(self.boss, tag=ANSWER), ["E01"])

    def test_a_text_probe_finds_nothing_for_a_caller_without_answers_read(self) -> None:
        self.assertEqual(self.codes(self.who, q=ANSWER), [])
        self.assertEqual(self.codes(self.boss, q=ANSWER), ["E01", "E02"])  # E01 by its tag

    def test_an_ordinary_search_still_works(self) -> None:
        self.assertEqual(self.codes(self.who, q="quiet well"), ["E03"])
        self.assertEqual(self.codes(self.who, tag="well"), ["E03"])
        self.assertEqual(self.codes(self.who, language="en"), ["E01", "E02", "E03"])  # no filter, no exclusion

    def test_duplicates_leave_out_a_riddle_that_names_its_own_answer(self) -> None:
        probe = f"The {ANSWER} waits and hums low."
        self.assertEqual([d["code"] for d in self.core.find_duplicates(self.who, probe)], [])
        self.assertEqual([d["code"] for d in self.core.find_duplicates(self.boss, probe)], ["E02"])

    def test_duplicates_give_a_coarse_similarity_to_a_caller_without_answers_read(self) -> None:
        probe = "A quiet well hums at the night."
        shown = self.core.find_duplicates(self.who, probe)[0]["ratio"]
        exact = self.core.find_duplicates(self.boss, probe)[0]["ratio"]
        self.assertEqual(shown, round(shown, 1))
        self.assertNotEqual(exact, round(exact, 1))

    def test_duplicates_are_capped_and_charged_by_word(self) -> None:
        with self.assertRaises(Invalid):
            self.core.find_duplicates(self.who, "a " * (MAX_CHECK_CHARS // 2 + 1))
        self.core.find_duplicates(self.who, "one two three")
        self.assertEqual(units_used(self.core, "reader"), 3)
        self.core.find_duplicates(self.who, words_text(100, "x"))
        with self.assertRaises(Forbidden):
            self.core.find_duplicates(self.who, words_text(100, "y"))

    def test_duplicates_are_capped_for_the_owner_too(self) -> None:
        with self.assertRaises(Invalid):
            self.core.find_duplicates(self.boss, "a" * (MAX_CHECK_CHARS + 1))

    def test_the_save_time_checks_still_work_for_a_caller_without_answers_read(self) -> None:
        self.core.checks(self.who, "E03")
        self.assertEqual(units_used(self.core, "reader"), 0)  # the stored line is not caller text


class EpisodeGlueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER)["id"])
        self.other = int(self.core.create_riddle(self.boss, language="en", text="Another line here.",
                                                 answer=OTHER, aliases=[ALIAS])["id"])
        self.core.record_episode(
            self.boss, self.rid, f"05{ANSWER}", project_slug=f"E05{ANSWER.title()}-final",
            folder_path=f"/videos/05{ANSWER}/E05{ANSWER.title()}", final_path=f"/videos/x{ANSWER}9/out.mp4",
            flow_account=f"acct{ANSWER}", platforms=f"yt,{OTHER}tt,{ALIAS}", language="en")
        self.reader = with_scopes("reader", ("riddles:read",))
        self.recorder = with_scopes("recorder", ("riddles:read", "episodes:write"))

    def check(self, rows: list[dict[str, object]]) -> None:
        text = json.dumps(rows).casefold()
        for secret in (ANSWER, OTHER, ALIAS):
            self.assertNotIn(secret, text)
        self.assertNotIn("[hidden]", text)
        self.assertIn(MESSAGE_HIDDEN.casefold(), text)

    def test_glued_answers_are_hidden_in_every_text_field(self) -> None:
        self.check(self.core.episodes(self.reader, self.rid))
        self.check(self.core.episodes(self.reader))

    def test_what_record_episode_returns_is_hidden_too(self) -> None:
        self.check([self.core.record_episode(self.recorder, self.rid, f"05{ANSWER}", credits_spent=2)])

    def test_the_owner_sees_them_as_stored(self) -> None:
        row = self.core.episodes(self.boss, self.rid)[0]
        self.assertEqual((row["number"], row["flow_account"]), (f"05{ANSWER}", f"acct{ANSWER}"))

    def test_other_fields_are_untouched(self) -> None:
        row = self.core.episodes(self.reader, self.rid)[0]
        self.assertEqual((row["language"], row["credits_spent"], row["riddle_id"]), ("en", 0.0, self.rid))


class ModelOutputFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER,
                                               aliases=[ALIAS])["id"])
        self.core.create_riddle(self.boss, language="en", text="Another line here.", answer=OTHER)
        self.who = writer()

    def ai(self, *replies: object) -> Ai:
        return Ai(self.core, Scripted(*replies), daily_cap=50.0, model_name="fake")

    def test_guesses_that_glue_the_answer_to_other_characters_are_dropped(self) -> None:
        reply = {"guesses": [f"x{ANSWER}", f"9{ANSWER}", f"{ALIAS}s", f"my{ANSWER}here", "a clock"]}
        self.assertEqual(self.ai(reply).guesses(self.who, self.rid), ["a clock"])

    def test_a_guess_naming_another_riddles_answer_is_scrubbed_for_a_caller_without_answers_read(self) -> None:
        shown = self.ai({"guesses": [f"x{OTHER}y", "a clock"]}).guesses(self.who, self.rid)
        self.assertNotIn(OTHER, json.dumps(shown))
        self.assertEqual(len(shown), 2)

    def test_cast_fields_that_glue_the_answer_are_dropped(self) -> None:
        reply = {"loc": f"pre{ANSWER}", "pal": "grey", "victim": f"05{ALIAS}", "teller": f"a {OTHER}b man"}
        cast = self.ai(reply).cast_draft(self.who, self.rid)
        self.assertEqual(cast["pal"], "grey")
        self.assertNotIn("loc", cast)
        self.assertNotIn("victim", cast)
        self.assertNotIn(OTHER, json.dumps(cast))  # another riddle's answer, scrubbed for this caller

    def test_the_reason_of_a_rating_is_cleaned_for_the_caller_and_before_it_is_stored(self) -> None:
        reply = {"difficulty": 3, "reason": f"too easy: pre{ANSWER}, 7{ALIAS} and x{OTHER}"}
        out = self.ai(reply).rate(self.who, self.rid)
        stored = self.core.conn.execute("SELECT reason FROM pending_change").fetchone()["reason"]
        for text in (out["reason"], stored, json.dumps(out["change"])):
            for secret in (ANSWER, ALIAS, OTHER):
                self.assertNotIn(secret, text)

    def test_the_owner_may_still_see_another_riddles_answer_in_a_reason_but_never_this_ones_glued(self) -> None:
        out = self.ai({"difficulty": 2, "reason": f"pre{ANSWER} and {OTHER}"}).rate(self.boss, self.rid)
        self.assertNotIn(ANSWER, out["reason"])
        self.assertIn(OTHER, out["reason"])


class AiCapEstimateTests(unittest.TestCase):
    def test_one_huge_prompt_is_refused_before_it_is_sent(self) -> None:
        core = make_core()
        model = Scripted("ok", "ok")
        ai = Ai(core, model, daily_cap=1.0, model_name="fake")
        who = talker()
        with self.assertRaises(Forbidden):
            ai.ask(who, "chat", "x" * 100_000, tier="strong")  # about 25,000 tokens, many times the cap
        self.assertEqual(model.prompts, [])
        self.assertEqual(core.ai_spend_today(who.name), 0.0)
        self.assertEqual(ai.ask(who, "chat", "a short prompt"), "ok")

    def test_the_overall_ceiling_uses_the_estimate_too(self) -> None:
        core = make_core()
        model = Scripted("ok")
        ai = Ai(core, model, daily_cap=10.0, model_name="fake")  # overall ceiling 50
        core.record_ai_run("x", "m", 0, 49.5, "someone-else")
        with self.assertRaises(Forbidden):
            ai.ask(talker(), "chat", "x" * 4000)  # about 1,000 tokens at 1 unit per 1k: 49.5 + 1.0 is over 50
        self.assertEqual(model.prompts, [])


if __name__ == "__main__":
    unittest.main()
