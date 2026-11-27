"""Sixth review: a chat row is hidden whole when any term, a proposal's included, matches it, and no prompt carries a
'[hidden]' mark; the daily create cap is counted in the transaction that inserts; a short alias cannot be proposed by
a caller without answers:read. Every answer here is a made-up fixture."""
import json
import tempfile
import threading
import unittest
from collections.abc import Iterable
from pathlib import Path
from unittest import mock

from riddles import core as core_module
from riddles.ai import Ai
from riddles.chat import Chat
from riddles.core import MESSAGE_HIDDEN, Core
from riddles.db import connect
from riddles.models import Forbidden, Invalid, Principal, admin, with_scopes

ANSWER = "zzfixtureanswerzz"
PENDING = "zzpendinganswerzz"
LATE = "zzlateanswerzz"
LINE = "I hum in the dark and nobody sees my face."

OPEN: list[Core] = []


def tearDownModule() -> None:
    for core in OPEN:
        core.conn.close()


def make_core(path: str = ":memory:") -> Core:
    core = Core(connect(path))
    OPEN.append(core)
    return core


def talker(name: str = "ann") -> Principal:
    return with_scopes(name, ("riddles:read", "ai:use"))


def writer(name: str = "writer") -> Principal:
    return with_scopes(name, ("riddles:read", "riddles:write", "ai:use"))


class Scripted:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return json.dumps({"reply": "ok"})


class ChatHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER, code="E01")
        self.model = Scripted()
        self.chat = Chat(self.core, Ai(self.core, self.model, daily_cap=50.0, model_name="fake", remote=True))

    def test_a_proposal_only_term_is_stored_as_the_placeholder_and_never_marked_later(self) -> None:
        self.core.propose_change(talker("proposer"), "E01", {"answer": PENDING}, "r", "ai:x")
        who = talker()
        first = self.chat.send(who, f"hello {PENDING} there")
        self.assertEqual(first["reply"], MESSAGE_HIDDEN)
        self.assertEqual(self.core.messages(who, int(first["session_id"]))[0]["content"], MESSAGE_HIDDEN)
        self.chat.send(who, "which word in my previous message was hidden?", int(first["session_id"]))
        self.assertEqual(len(self.model.prompts), 1)
        self.assertNotIn("[hidden]", self.model.prompts[0])
        self.assertNotIn(PENDING, self.model.prompts[0])

    def test_a_row_stored_before_a_term_was_added_goes_to_the_model_as_the_placeholder(self) -> None:
        who = talker()
        first = self.chat.send(who, f"hello {LATE} there")
        self.core.update_riddle(self.boss, "E01", {"aliases": [LATE]}, strict=False)
        self.chat.send(who, "which word in my previous message was hidden?", int(first["session_id"]))
        prompt = self.model.prompts[-1]
        self.assertNotIn("[hidden]", prompt)
        self.assertNotIn(LATE, prompt)
        self.assertIn(MESSAGE_HIDDEN, prompt)

    def test_a_tool_result_that_redaction_would_change_goes_back_as_the_placeholder(self) -> None:
        self.core.create_riddle(self.boss, language="en", text="A line.", code="E02", notes=f"x {LATE} y", strict=False)
        replies = iter([{"tool": "get_riddle", "args": {"ref": "E02"}}, {"reply": "done"}])
        prompts: list[str] = []

        def backend(prompt: str) -> str:
            prompts.append(prompt)
            return json.dumps(next(replies))

        chat = Chat(self.core, Ai(self.core, backend, daily_cap=50.0, model_name="fake", remote=True))
        self.core.update_riddle(self.boss, "E01", {"aliases": [LATE]}, strict=False)
        chat.send(talker("bob"), "show me E02")
        self.assertNotIn("[hidden]", prompts[-1])
        self.assertNotIn(LATE, prompts[-1])

    def test_the_owner_prompt_keeps_its_marks(self) -> None:
        first = self.chat.send(self.boss, f"hello {ANSWER} there")
        self.chat.send(self.boss, "again", int(first["session_id"]))
        self.assertIn("[hidden]", self.model.prompts[-1])


class CreateCapTests(unittest.TestCase):
    def test_parallel_creates_cannot_pass_the_daily_cap_together(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(core_module, "MAX_CREATES_PER_DAY", 3):
            core = make_core(str(Path(tmp) / "riddles.db"))
            who = writer()
            for i in range(2):
                core.create_riddle(who, language="en", text=f"line number {i}", code=f"A{i}")
            threads = 6
            gate = threading.Barrier(threads)
            real = core._charge_stored

            def charge(who: Principal, texts: Iterable[str] = (), terms: int = 0) -> None:
                real(who, texts, terms)
                gate.wait(timeout=10)  # every thread has passed the early check before any of them inserts

            results: list[str] = []

            def create(i: int) -> None:
                try:
                    core.create_riddle(who, language="en", text=f"parallel line {i}", code=f"P{i}")
                    results.append("ok")
                except Forbidden:
                    results.append("refused")

            with mock.patch.object(core, "_charge_stored", side_effect=charge):
                pool = [threading.Thread(target=create, args=(i,)) for i in range(threads)]
                for t in pool:
                    t.start()
                for t in pool:
                    t.join()
            self.assertEqual(results.count("ok"), 1)
            row = core.conn.execute("SELECT COUNT(*) AS n FROM riddle WHERE created_by = ?", (who.name,)).fetchone()
            self.assertEqual(int(row["n"]), 3)
            core.conn.close()
            OPEN.remove(core)


class ShortAliasProposalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.core.create_riddle(admin(), language="en", text=LINE, answer=ANSWER, code="E01")

    def test_a_short_alias_proposal_by_a_non_reader_is_refused(self) -> None:
        with self.assertRaises(Invalid):
            self.core.propose_change(talker(), "E01", {"aliases": ["ab"]}, "r", "ai:x")
        with self.assertRaises(Invalid):
            self.core.propose_change(talker(), "E01", {"answer": "ab"}, "r", "ai:x")

    def test_a_normal_alias_proposal_works(self) -> None:
        change = self.core.propose_change(talker(), "E01", {"aliases": [PENDING]}, "r", "ai:x")
        self.assertEqual(change["status"], "pending")

    def test_the_owner_may_propose_a_short_alias(self) -> None:
        change = self.core.propose_change(admin(), "E01", {"aliases": ["ab"]}, "r", "ai:x")
        self.assertEqual(change["status"], "pending")


if __name__ == "__main__":
    unittest.main()
