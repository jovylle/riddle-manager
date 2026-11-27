"""Core behaviour and answer safety. Every answer here is a made-up fixture, never a real riddle answer."""
import json
import tempfile
import unittest
from pathlib import Path

from riddles import leak
from riddles.core import CHECK_MESSAGE, MESSAGE_HIDDEN, WORD_BUDGET_PER_HOUR, Core
from riddles.db import connect
from riddles.models import Conflict, Forbidden, Invalid, NotFound, Principal, admin, with_scopes

ANSWER = "zorbulon"
ALIAS = "zorb"
LINE = "I hum in the dark and nobody sees my face."


OPEN: list[Core] = []


def tearDownModule() -> None:
    for core in OPEN:
        core.conn.close()


def make() -> tuple[Core, Principal, Principal]:
    core = Core(connect(":memory:"))
    OPEN.append(core)
    video = with_scopes("video-thread", ("riddles:read", "episodes:write"))
    return core, admin(), video


def seeded() -> tuple[Core, Principal, Principal, int]:
    core, boss, video = make()
    r = core.create_riddle(boss, language="en", text=LINE, answer=ANSWER, aliases=[ALIAS], tags=["Dark"],
                           notes=f"the answer is {ANSWER}", theme=f"{ANSWER} nights", status="approved",
                           strict=False)  # old data: the redaction layer must still hide it
    return core, boss, video, int(r["id"])


class LeakTests(unittest.TestCase):
    def test_normalise_ignores_case_accents_and_punctuation(self) -> None:
        self.assertEqual(leak.normalise("Zór-BULON!")[0], "zorbulon")

    def test_hits_are_positions_in_the_original_text(self) -> None:
        hits = leak.find_hits("see Zor-bulon here", [ANSWER])
        self.assertEqual(hits, [{"start": 4, "end": 13}])

    def test_short_terms_match_whole_words_only(self) -> None:
        self.assertEqual(leak.find_hits("a to be", ["to"]), [{"start": 2, "end": 4}])
        self.assertEqual(leak.find_hits("a stone", ["to"]), [])

    def test_hyphen_space_and_joined_forms_all_match(self) -> None:
        for text in ("Zor-bulon waits", "zor bulon waits", "ZORBULON waits"):
            self.assertEqual(len(leak.find_word_hits(text, [ANSWER])), 1, text)
        self.assertEqual(len(leak.find_word_hits("hollowbone here", ["hollow bone"])), 1)
        self.assertEqual(len(leak.find_word_hits("the ox waits", ["ox"])), 1)

    def test_word_hits_do_not_match_inside_other_words(self) -> None:
        self.assertEqual(leak.find_word_hits("a clear voice", ["ice"]), [])
        self.assertEqual(len(leak.find_word_hits("cold ice", ["ice"])), 1)

    def test_word_hits_match_plural_of_long_terms(self) -> None:
        self.assertEqual(len(leak.find_word_hits("two lanterns", ["lantern"])), 1)

    def test_redact_replaces_every_hit(self) -> None:
        self.assertEqual(leak.redact("zorbulon and Zorbulon", [ANSWER]), "[hidden] and [hidden]")


class AnswerSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.boss, self.video, self.rid = seeded()

    def test_thread_token_never_sees_answer_or_aliases(self) -> None:
        got = self.core.get_riddle(self.video, self.rid)
        self.assertNotIn("answer", got)
        self.assertNotIn("aliases", got)
        listed = self.core.list_riddles(self.video)["items"][0]
        self.assertNotIn("answer", listed)
        self.assertNotIn(ANSWER, json.dumps(got))
        self.assertNotIn(ANSWER, json.dumps(listed))

    def test_free_text_fields_are_redacted_for_thread_token(self) -> None:
        got = self.core.get_riddle(self.video, self.rid)
        self.assertEqual(got["notes"], MESSAGE_HIDDEN)  # whole, never with a mark that shows where the word was
        self.assertEqual(got["theme"], MESSAGE_HIDDEN)

    def test_admin_sees_the_answer(self) -> None:
        got = self.core.get_riddle(self.boss, self.rid)
        self.assertEqual(got["answer"], ANSWER)
        self.assertEqual(got["aliases"], [ALIAS])

    def test_versions_hide_the_answer_from_thread_token(self) -> None:
        clean = {"aliases": [], "theme": "quiet nights", "notes": ""}
        self.core.update_riddle(self.boss, self.rid, {"answer": "newword", **clean})
        versions = self.core.versions(self.video, self.rid)
        self.assertTrue(all("answer" not in v for v in versions))
        self.assertIn("answer", self.core.versions(self.boss, self.rid)[0])

    def test_thread_token_cannot_write(self) -> None:
        with self.assertRaises(Forbidden):
            self.core.update_riddle(self.video, self.rid, {"text": "x y z"})
        with self.assertRaises(Forbidden):
            self.core.create_riddle(self.video, language="en", text="hello there")

    def test_check_text_gives_a_thread_only_yes_or_no_and_never_the_term(self) -> None:
        text = f"a caption about {ALIAS}"
        result = self.core.check_text(self.video, self.rid, text)
        self.assertEqual(result, {"ok": False, "message": CHECK_MESSAGE})  # no count, no offsets
        self.assertNotIn(ALIAS, json.dumps(result))
        owner = self.core.check_text(self.boss, self.rid, text)
        self.assertEqual((owner["hit_count"], owner["hits"]), (1, [{"start": 16, "end": 20}]))
        self.assertEqual(self.core.check_text(self.video, self.rid, "a clean caption"),
                         {"ok": True, "message": CHECK_MESSAGE})

    def test_check_text_rejects_probe_sized_input(self) -> None:
        with self.assertRaises(Invalid):
            self.core.check_text(self.video, self.rid, "a" * 5000)

    def test_hyphenated_answer_in_a_line_is_caught(self) -> None:
        self.core.update_riddle(self.boss, self.rid, {"text": "Zor-bulon shows the pale face"}, strict=False)
        self.assertIn("answer_in_line", [c["code"] for c in self.core.checks(self.video, self.rid)])
        self.assertIsNone(self.core.next_riddle(self.video, "en"))

    def test_writes_that_name_the_answer_are_refused(self) -> None:
        for field, value in (("text", f"The {ANSWER} waits"), ("theme", ANSWER), ("notes", f"it is {ANSWER}"),
                             ("tags", [ALIAS])):
            with self.assertRaises(Conflict, msg=field):
                self.core.update_riddle(self.boss, self.rid, {field: value})
        with self.assertRaises(Conflict):
            self.core.set_cast(self.boss, self.rid, {"line": f"the {ANSWER} clicks"})
        with self.assertRaises(Conflict):
            self.core.create_riddle(self.boss, language="en", text=f"I am {ANSWER}", answer=ANSWER)

    def test_changing_the_answer_checks_the_existing_fields(self) -> None:
        with self.assertRaises(Conflict):
            self.core.update_riddle(self.boss, self.rid, {"answer": "face"})

    def test_search_does_not_reach_theme_or_tags_for_a_thread_token(self) -> None:
        self.assertEqual(self.core.list_riddles(self.video, q="nights")["total"], 0)
        self.assertEqual(self.core.list_riddles(self.boss, q="nights")["total"], 1)

    def test_cast_line_is_redacted_for_a_thread_token(self) -> None:
        self.core.set_cast(self.boss, self.rid, {"line": f"the {ANSWER} clicks"}, strict=False)
        self.assertEqual(self.core.get_cast(self.video, self.rid)["line"], MESSAGE_HIDDEN)

    def test_pending_change_reason_is_scrubbed(self) -> None:
        ai = with_scopes("ai", ("riddles:read", "ai:use"))
        change = self.core.propose_change(ai, self.rid, {"difficulty": 3}, f"since {ANSWER} is easy", "ai:x")
        self.assertNotIn(ANSWER, json.dumps(change))

    def test_accept_is_atomic_when_the_edit_is_refused(self) -> None:
        ai = with_scopes("ai", ("riddles:read", "ai:use"))
        change = self.core.propose_change(ai, self.rid, {"text": "A harmless new line here."}, "x", "ai:x")
        clean = {"aliases": [], "theme": "quiet", "notes": ""}
        self.core.update_riddle(self.boss, self.rid, {"answer": "harmless", **clean})
        with self.assertRaises(Conflict):
            self.core.accept_change(self.boss, change["id"])
        self.assertEqual(len(self.core.pending_changes(self.boss)), 1)

    def test_check_text_log_stores_no_term(self) -> None:
        self.core.check_text(self.video, self.rid, f"leaky {ANSWER} caption")
        rows = self.core.conn.execute("SELECT * FROM leak_check").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertNotIn(ANSWER, json.dumps([dict(r) for r in rows]))

    def test_check_text_is_rate_limited_for_thread_token(self) -> None:
        for _ in range(WORD_BUDGET_PER_HOUR):  # one word a call is one unit a call
            self.core.check_text(self.video, self.rid, "probe")
        with self.assertRaises(Forbidden):
            self.core.check_text(self.video, self.rid, "probe")
        self.core.check_text(self.boss, self.rid, "admin is not limited")

    def test_scrub_removes_answer_from_ai_output_for_thread_token(self) -> None:
        self.assertEqual(self.core.scrub_for(self.video, self.rid, f"maybe {ANSWER}?"), "maybe [hidden]?")
        self.assertIn(ANSWER, self.core.scrub_for(self.boss, self.rid, f"maybe {ANSWER}?"))

    def test_pending_change_hides_answer_field_from_thread_token(self) -> None:
        ai = with_scopes("ai", ("riddles:read", "ai:use"))
        change = self.core.propose_change(ai, self.rid, {"text": "A new line here.", "answer": "other"}, "test", "ai:x")
        self.assertNotIn("answer", change["fields"])
        self.assertIn("answer", self.core.get_change(self.boss, change["id"])["fields"])

    def test_secret_for_ai_needs_ai_and_write_scopes(self) -> None:
        with self.assertRaises(Forbidden):
            self.core.secret_for_ai(self.video, self.rid)
        self.assertEqual(self.core.secret_for_ai(self.boss, self.rid), (ANSWER, [ALIAS]))

    def test_prompt_export_has_line_and_cast_but_no_answer(self) -> None:
        self.core.set_cast(self.boss, self.rid, {"loc": "an empty hall", "teller": "a tall shape"})
        out = self.core.prompt_export(self.video, self.rid)
        self.assertEqual(out["line"], LINE)
        self.assertEqual(out["cast"]["loc"], "an empty hall")
        self.assertNotIn(ANSWER, json.dumps(out))

    def test_prompt_export_refuses_when_cast_names_the_answer(self) -> None:
        self.core.set_cast(self.boss, self.rid, {"loc": f"a room full of {ANSWER}"}, strict=False)
        with self.assertRaises(Conflict):
            self.core.prompt_export(self.video, self.rid)

    def test_next_riddle_skips_a_line_that_names_its_answer(self) -> None:
        bad = self.core.create_riddle(self.boss, language="en", text=f"I am a {ANSWER} indeed", answer=ANSWER,
                                      status="approved", code="B1", strict=False)
        self.core.set_status(self.boss, self.rid, "draft")
        self.assertIsNone(self.core.next_riddle(self.video, "en"))
        self.assertEqual(bad["code"], "B1")

    def test_wrong_guess_rejects_the_answer_and_aliases(self) -> None:
        for bad in (ANSWER, ALIAS.upper(), f"a {ANSWER}"):
            with self.assertRaises(Invalid):
                self.core.add_wrong_guess(self.boss, self.rid, bad)
        self.assertEqual(self.core.add_wrong_guess(self.boss, self.rid, "a window"), ["a window"])

    def test_checks_warn_without_echoing_the_answer(self) -> None:
        self.core.update_riddle(self.boss, self.rid, {"text": f"the {ANSWER} sits quietly"}, strict=False)
        found = self.core.checks(self.video, self.rid)
        self.assertIn("answer_in_line", [c["code"] for c in found])
        self.assertNotIn(ANSWER, json.dumps(found))


class RiddleCrudTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core, self.boss, self.video, self.rid = seeded()

    def test_codes_are_generated_per_language(self) -> None:
        a = self.core.create_riddle(self.boss, language="tl", text="Isang bugtong dito.")
        b = self.core.create_riddle(self.boss, language="tl", text="Isa pang bugtong.")
        e = self.core.create_riddle(self.boss, language="en", text="Another riddle here.")
        self.assertEqual((a["code"], b["code"], e["code"]), ("T01", "T02", "E02"))

    def test_duplicate_code_conflicts(self) -> None:
        with self.assertRaises(Conflict):
            self.core.create_riddle(self.boss, language="en", text="hello again", code="E01")

    def test_validation(self) -> None:
        with self.assertRaises(Invalid):
            self.core.create_riddle(self.boss, language="fr", text="bonjour")
        with self.assertRaises(Invalid):
            self.core.update_riddle(self.boss, self.rid, {"difficulty": 9})
        with self.assertRaises(Invalid):
            self.core.update_riddle(self.boss, self.rid, {"status": "nope"})
        with self.assertRaises(Invalid):
            self.core.update_riddle(self.boss, self.rid, {"created_at": "x"})

    def test_every_text_change_writes_a_version_and_can_be_restored(self) -> None:
        self.core.update_riddle(self.boss, self.rid, {"text": "A second wording here."}, reason="reword")
        versions = self.core.versions(self.boss, self.rid)
        self.assertEqual([v["reason"] for v in versions], ["reword", "created"])
        self.core.restore_version(self.boss, self.rid, versions[1]["id"])
        self.assertEqual(self.core.get_riddle(self.boss, self.rid)["text"], LINE)
        self.assertEqual(len(self.core.versions(self.boss, self.rid)), 3)

    def test_soft_delete_hides_and_restores(self) -> None:
        self.core.delete_riddle(self.boss, self.rid)
        with self.assertRaises(NotFound):
            self.core.get_riddle(self.boss, self.rid)
        self.assertEqual(self.core.list_riddles(self.boss)["total"], 0)
        self.assertEqual(self.core.list_riddles(self.boss, include_deleted=True)["total"], 1)
        self.core.undelete_riddle(self.boss, self.rid)
        self.assertEqual(self.core.get_riddle(self.boss, "E01")["id"], self.rid)

    def test_list_filters_and_search(self) -> None:
        self.core.create_riddle(self.boss, language="tl", text="Bugtong sa dilim.", tags=["gabi"])
        self.assertEqual(self.core.list_riddles(self.boss, language="tl")["total"], 1)
        self.assertEqual(self.core.list_riddles(self.boss, status="approved")["total"], 1)
        self.assertEqual(self.core.list_riddles(self.boss, tag="gabi")["total"], 1)
        self.assertEqual(self.core.list_riddles(self.boss, q="dilim")["total"], 1)
        self.assertEqual(self.core.list_riddles(self.boss, q="nothing-here")["total"], 0)

    def test_next_riddle_filters_by_language_and_status(self) -> None:
        got = self.core.next_riddle(self.video, "en")
        self.assertIsNotNone(got)
        self.assertEqual(got["code"] if got else "", "E01")
        self.assertIsNone(self.core.next_riddle(self.video, "tl"))

    def test_episode_and_mark_posted_for_thread_token(self) -> None:
        self.core.record_episode(self.video, self.rid, "07", project_slug="ep-07", credits_spent=12.5)
        self.core.mark_posted(self.video, self.rid, "07", "tiktok")
        episode = self.core.episodes(self.video, self.rid)[0]
        self.assertEqual((episode["project_slug"], episode["platforms"]), ("ep-07", "tiktok"))
        self.assertIsNotNone(episode["posted_at"])
        self.assertEqual(self.core.get_riddle(self.video, self.rid)["status"], "used")

    def test_duplicates_are_detected(self) -> None:
        self.core.create_riddle(self.boss, language="en", text="I hum in the dark and nobody sees my face!")
        self.assertIn("near_duplicate", [c["code"] for c in self.core.checks(self.boss, self.rid)])

    def test_too_long_line_warns(self) -> None:
        long_line = " ".join(["word"] * 40)
        r = self.core.create_riddle(self.boss, language="en", text=long_line)
        self.assertIn("too_long", [c["code"] for c in self.core.checks(self.boss, r["id"])])

    def test_pending_change_flow(self) -> None:
        ai = with_scopes("ai", ("riddles:read", "ai:use"))
        change = self.core.propose_change(ai, self.rid, {"text": "I hum where no one looks."}, "tighten", "ai:test")
        self.assertEqual(self.core.get_riddle(self.boss, self.rid)["text"], LINE)
        self.assertEqual(len(self.core.pending_changes(self.boss)), 1)
        self.core.accept_change(self.boss, change["id"])
        self.assertEqual(self.core.get_riddle(self.boss, self.rid)["text"], "I hum where no one looks.")
        self.assertEqual(self.core.versions(self.boss, self.rid)[0]["author"], "ai:test")
        with self.assertRaises(Conflict):
            self.core.accept_change(self.boss, change["id"])
        other = self.core.propose_change(ai, self.rid, {"text": "Another line here."}, "x", "ai:test")
        self.core.reject_change(self.boss, other["id"])
        self.assertEqual(self.core.pending_changes(self.boss), [])
        with self.assertRaises(Forbidden):
            self.core.accept_change(ai, other["id"])

    def test_ai_spend_adds_up(self) -> None:
        self.core.record_ai_run("edit", "m", tokens=10, cost=1.5)
        self.core.record_ai_run("edit", "m", tokens=10, cost=0.5)
        self.assertEqual(self.core.ai_spend_today(), 2.0)

    def test_chat_session_round_trip(self) -> None:
        s = self.core.create_session(self.boss, "t")
        self.core.add_message(self.boss, s["id"], "user", "hi")
        self.assertEqual([m["content"] for m in self.core.messages(self.boss, s["id"])], ["hi"])
        with self.assertRaises(NotFound):
            self.core.add_message(self.boss, 999, "user", "x")

    def test_backup_if_due_skips_a_fresh_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNotNone(self.core.backup_if_due(self.boss, Path(tmp)))
            self.assertIsNone(self.core.backup_if_due(self.boss, Path(tmp)))

    def test_backup_copies_and_prunes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = self.core.backup(self.boss, Path(tmp), keep=1)
            self.assertTrue(first.exists())
            self.assertEqual(first.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
