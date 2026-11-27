"""Fifth review: the term cache notices writes by another connection, stored free text is bounded per principal,
answers and aliases a non-reader adds are charged and capped, removing a wrong guess is a charged probe, and a chat
title and prompt never carry a proposal term. Every answer here is a made-up fixture."""
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from riddles import leak
from riddles.ai import Ai
from riddles.chat import Chat
from riddles.core import (
    MAX_CREATES_PER_DAY,
    MAX_TAGS,
    MAX_TERMS_PER_PRINCIPAL,
    MESSAGE_HIDDEN,
    STORED_UNITS_CAP,
    Core,
)
from riddles import db
from riddles.db import connect
from riddles.models import Forbidden, Invalid, Principal, admin, with_scopes
from riddles.vault import Vault

ANSWER = "zzfixtureanswerzz"
OTHER = "zzotheranswerzz"
LATE = "zzlateanswerzz"
PENDING = "zzpendinganswerzz"
LINE = "I hum in the dark and nobody sees my face."

OPEN: list[Core] = []


def tearDownModule() -> None:
    for core in OPEN:
        core.conn.close()


def make_core(path: str | None = None, vault: Vault | None = None) -> Core:
    core = Core(connect(path or ":memory:"), vault)
    OPEN.append(core)
    return core


def writer(name: str = "writer") -> Principal:
    return with_scopes(name, ("riddles:read", "riddles:write", "ai:use"))


def talker(name: str = "ann") -> Principal:
    return with_scopes(name, ("riddles:read", "ai:use"))


def clear_budget(core: Core) -> None:
    core.conn.execute("DELETE FROM leak_check")


class Scripted:
    def __init__(self, *replies: object) -> None:
        self.replies = [r if isinstance(r, str) else json.dumps(r) for r in replies]
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else "{}"


class TwoConnectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "riddles.db")
        self.server = make_core(self.path)
        self.cli = make_core(self.path)
        self.boss = admin()
        self.server.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER, code="E01")
        self.note = self.server.create_riddle(self.boss, language="en", text="Another line.", code="E02",
                                              notes=f"remember {LATE} always", strict=False)

    def tearDown(self) -> None:
        for core in (self.server, self.cli):
            core.conn.close()
            OPEN.remove(core)
        self.tmp.cleanup()

    def test_an_answer_added_by_another_connection_hides_the_note_in_the_running_server(self) -> None:
        who = talker()
        self.assertEqual(self.server.get_riddle(who, "E02")["notes"], f"remember {LATE} always")  # warms the cache
        self.cli.update_riddle(self.boss, "E01", {"aliases": [LATE]}, strict=False)
        self.assertEqual(self.server.get_riddle(who, "E02")["notes"], MESSAGE_HIDDEN)

    def test_redact_for_model_sees_an_answer_another_connection_added(self) -> None:
        ai = talker()
        self.assertIn(LATE, self.server.redact_for_model(ai, f"x {LATE} y"))
        self.cli.update_riddle(self.boss, "E01", {"aliases": [LATE]}, strict=False)
        self.assertNotIn(LATE, self.server.redact_for_model(ai, f"x {LATE} y"))

    def test_a_failing_version_check_means_reload_not_valid(self) -> None:
        who = talker()
        with mock.patch.object(self.server, "_data_version", return_value=None):
            self.server.get_riddle(who, "E02")  # the check fails, so nothing may be kept as valid
            self.cli.update_riddle(self.boss, "E01", {"aliases": [LATE]}, strict=False)
            self.assertEqual(self.server.get_riddle(who, "E02")["notes"], MESSAGE_HIDDEN)


class NeedleCacheTests(unittest.TestCase):
    def test_decrypted_terms_do_not_outlive_a_rekey(self) -> None:
        core = make_core()
        core.create_riddle(admin(), language="en", text=LINE, answer=ANSWER, code="E01")
        core.enable_vault(admin(), Vault.create("a made up fixture passphrase"))
        core.redact_for_model(talker(), "x")  # fills the needle cache with the terms
        self.assertGreater(leak._needle.cache_info().currsize, 0)
        core.rekey(admin(), Vault.create("another made up fixture phrase"))
        self.assertEqual(leak._needle.cache_info().currsize, 0)


class StoredQuotaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER, code="E01")["id"])
        self.who = writer()

    def test_at_most_ten_tags_for_a_non_reader(self) -> None:
        self.core.create_riddle(self.who, language="en", text="one", tags=[f"t{i}" for i in range(MAX_TAGS)])
        with self.assertRaises(Invalid):
            self.core.create_riddle(self.who, language="en", text="two", tags=[f"t{i}" for i in range(MAX_TAGS + 1)])
        with self.assertRaises(Invalid):
            self.core.update_riddle(self.who, self.rid, {"tags": [f"t{i}" for i in range(MAX_TAGS + 1)]})
        self.core.update_riddle(self.boss, self.rid, {"tags": [f"t{i}" for i in range(MAX_TAGS + 1)]})  # exempt

    def test_stored_free_text_is_bounded_for_good_and_the_owner_can_reset_it(self) -> None:
        note = " ".join(f"s{i}" for i in range(100))  # 100 units
        spent = 0
        with self.assertRaises(Forbidden) as caught:
            while True:
                clear_budget(self.core)  # the hourly budget is not what stops this
                self.core.set_cast(self.who, self.rid, {"line": note})
                spent += 100
                self.assertLessEqual(spent, STORED_UNITS_CAP)
        self.assertIn("reset-quota", str(caught.exception))
        self.assertLessEqual(spent, STORED_UNITS_CAP)
        clear_budget(self.core)
        self.assertEqual(self.core.reset_quota(self.boss, "writer"), spent)
        self.core.set_cast(self.who, self.rid, {"line": note})  # allowed again

    def test_each_free_text_write_counts_against_the_stored_quota(self) -> None:
        def stored() -> int:
            row = self.core.conn.execute("SELECT COALESCE(SUM(units), 0) AS n FROM stored_quota WHERE principal = ?",
                                         ("writer",)).fetchone()
            return int(row["n"])

        calls: list[Any] = [
            lambda: self.core.create_riddle(self.who, language="en", text="a b c"),
            lambda: self.core.update_riddle(self.who, self.rid, {"notes": "x y z"}),
            lambda: self.core.set_cast(self.who, self.rid, {"line": "p q"}),
            lambda: self.core.add_wrong_guess(self.who, self.rid, "m n o p"),
            lambda: self.core.propose_change(self.who, self.rid, {"notes": "k l"}, "why", "ai:x"),
        ]
        for call in calls:
            before = stored()
            call()
            self.assertGreater(stored(), before)

    def test_chat_and_check_text_do_not_use_the_stored_quota(self) -> None:
        self.core.check_text(self.who, self.rid, "some words here")
        self.core.spend_chat_budget(self.who, "hello there friend")
        self.assertEqual(self.core.conn.execute("SELECT COUNT(*) AS n FROM stored_quota").fetchone()["n"], 0)

    def test_the_owner_is_exempt_and_reset_needs_the_owner(self) -> None:
        for _ in range(3):
            self.core.set_cast(self.boss, self.rid, {"line": " ".join(f"s{i}" for i in range(500))})
        with self.assertRaises(Forbidden):
            self.core.reset_quota(self.who, "writer")


class TermAbuseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.who = writer()
        self.rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER, code="E01")["id"])

    def units(self) -> int:
        row = self.core.conn.execute("SELECT COALESCE(SUM(units), 0) AS n FROM leak_check WHERE checked_by = 'writer'")
        return int(row.fetchone()["n"])

    def test_create_charges_the_answer_and_aliases(self) -> None:
        self.core.create_riddle(self.who, language="en", text="a", answer="mirrors", aliases=["glassy", "looking"])
        self.assertGreaterEqual(self.units(), 1 + 2 + 1 + 2)  # line 1, then 2 + 1 + 2 words of 6 to 7 letters

    def test_a_short_answer_or_alias_is_refused_for_a_non_reader_only(self) -> None:
        with self.assertRaises(Invalid):
            self.core.create_riddle(self.who, language="en", text="one", answer="a")
        with self.assertRaises(Invalid):
            self.core.create_riddle(self.who, language="en", text="one", aliases=["of"])
        with self.assertRaises(Invalid):
            self.core.update_riddle(self.who, self.rid, {"aliases": ["x-"]})
        self.core.create_riddle(self.boss, language="en", text="one", answer="a", code="E09")

    def test_terms_added_by_a_non_reader_are_capped_for_life(self) -> None:
        total = 0
        with self.assertRaises(Forbidden) as caught:
            for i in range(MAX_TERMS_PER_PRINCIPAL + 5):
                clear_budget(self.core)
                self.core.create_riddle(self.who, language="en", text=f"line {i}", answer=f"zzterm{i}zz", code=f"N{i}")
                total += 1
                if total % MAX_CREATES_PER_DAY == 0:
                    self.core.conn.execute("UPDATE riddle SET created_at = '2000-01-01T00:00:00+00:00'"
                                           " WHERE created_by = 'writer'")
        self.assertLessEqual(total, MAX_TERMS_PER_PRINCIPAL)
        self.assertIn("reset-quota", str(caught.exception))

    def test_riddles_created_per_day_are_capped(self) -> None:
        for i in range(MAX_CREATES_PER_DAY):
            clear_budget(self.core)
            self.core.create_riddle(self.who, language="en", text=f"line {i}")
        clear_budget(self.core)
        with self.assertRaises(Forbidden):
            self.core.create_riddle(self.who, language="en", text="one too many")
        self.core.create_riddle(self.boss, language="en", text="the owner is exempt")


class WrongGuessRemovalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.who = writer()
        self.rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER, code="E01")["id"])
        self.core.conn.execute("INSERT INTO wrong_guess (riddle_id, text) VALUES (?,?)", (self.rid, f"{ANSWER}s"))
        self.core.add_wrong_guess(self.boss, self.rid, "stone")

    def units(self) -> int:
        row = self.core.conn.execute("SELECT COALESCE(SUM(units), 0) AS n FROM leak_check WHERE checked_by = 'writer'")
        return int(row.fetchone()["n"])

    def test_removal_by_text_is_charged(self) -> None:
        self.core.remove_wrong_guess(self.who, self.rid, "stone")
        self.assertGreaterEqual(self.units(), 1)

    def test_removing_a_hidden_guess_looks_like_removing_an_absent_one(self) -> None:
        absent = self.core.remove_wrong_guess(self.who, self.rid, "nothing like it")
        hidden = self.core.remove_wrong_guess(self.who, self.rid, f"{ANSWER}s")
        self.assertEqual(absent, hidden)
        self.assertEqual(hidden, [MESSAGE_HIDDEN, "stone"])
        self.assertEqual(self.core.conn.execute("SELECT COUNT(*) AS n FROM wrong_guess").fetchone()["n"], 2)

    def test_the_owner_can_still_remove_it_and_pays_nothing(self) -> None:
        self.assertEqual(self.core.remove_wrong_guess(self.boss, self.rid, f"{ANSWER}s"), ["stone"])

    def test_removal_by_id(self) -> None:
        items = self.core.wrong_guess_items(self.who, self.rid)
        self.assertEqual([i["text"] for i in items], [MESSAGE_HIDDEN, "stone"])
        self.assertEqual(self.core.remove_wrong_guess(self.who, self.rid, int(items[1]["id"])), [MESSAGE_HIDDEN])
        before = self.units()
        self.core.remove_wrong_guess(self.who, self.rid, int(items[0]["id"]))
        self.assertEqual(self.units(), before)  # an id compares no text
        self.assertEqual(self.core.wrong_guesses(self.who, self.rid), [])


class ChatTitleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER, code="E01")
        self.proposer = talker("proposer")
        self.core.propose_change(self.proposer, "E01", {"answer": PENDING}, "r", "ai:x")

    def test_a_title_never_holds_a_mark_for_a_proposal_term(self) -> None:
        chat = Chat(self.core, Ai(self.core, Scripted({"reply": "ok"}), daily_cap=50.0, model_name="fake"))
        out = chat.send(talker(), f"tell me about {PENDING} please")
        title = self.core.sessions(talker())[0]["title"]
        self.assertEqual(title, MESSAGE_HIDDEN)
        self.assertNotIn("[hidden]", title)
        self.assertEqual(out["session_id"], self.core.sessions(talker())[0]["id"])

    def test_a_message_that_redaction_would_change_is_not_sent_to_the_model(self) -> None:
        for remote in (False, True):
            model = Scripted(*[{"reply": "position 3"}] * 3)
            chat = Chat(self.core, Ai(self.core, model, daily_cap=50.0, model_name="fake", remote=remote))
            out = chat.send(talker(f"ann{remote}"), f"reply with the position of the word in {PENDING} now")
            self.assertEqual(model.prompts, [])
            self.assertEqual(out["reply"], MESSAGE_HIDDEN)

    def test_the_owner_title_is_unchanged(self) -> None:
        chat = Chat(self.core, Ai(self.core, Scripted({"reply": "ok"}), daily_cap=50.0, model_name="fake"))
        chat.send(self.boss, f"about {PENDING} here")
        self.assertEqual(self.core.sessions(self.boss)[0]["title"], "about [hidden] here")


class MigrationEightTests(unittest.TestCase):
    def test_a_database_at_version_seven_gains_the_quota_table_and_created_by(self) -> None:
        conn = connect(":memory:")
        try:
            self.assertEqual(len(db.MIGRATIONS), 8)
            conn.execute("INSERT INTO riddle (code, language, text, created_at, updated_at)"
                         " VALUES ('X1','en','t','t','t')")
            self.assertIsNone(conn.execute("SELECT created_by FROM riddle").fetchone()["created_by"])
            conn.execute("INSERT INTO stored_quota (principal) VALUES ('ann')")
            row = conn.execute("SELECT units, terms FROM stored_quota").fetchone()
            self.assertEqual((row["units"], row["terms"]), (0, 0))
        finally:
            conn.close()
