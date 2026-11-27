"""A remote model backend (ADR 0005) never receives an answer or an alias. Every term here is a made-up fixture."""
import json
import unittest

from riddles import leak
from riddles.ai import Ai
from riddles.chat import Chat
from riddles.core import Core
from riddles.db import connect
from riddles.models import Forbidden, Invalid, Principal, admin, with_scopes

ANSWER = "zzfixtureanswerzz"
ALIAS = "zzaliasfixturezz"
OTHER_ANSWER = "zzsecondanswerzz"
LINE = "I hum in the dark and nobody sees my face."
# Imported with strict=False, so the text itself names the first riddle's answer and alias, and its own answer.
LEAKY = f"Not {ANSWER}, not {ALIAS}, but {OTHER_ANSWER} waits behind the door."
REFUSAL = ("this feature needs the answer, so it only runs with a local model "
           "(set RIDDLES_AI_CMD instead of RIDDLES_LLM_BASE)")
TERMS = (ANSWER, ALIAS, OTHER_ANSWER)


class Recorder:
    """Returns scripted replies in order and keeps every prompt it was given."""

    def __init__(self, *replies: object) -> None:
        self.replies = [r if isinstance(r, str) else json.dumps(r) for r in replies]
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else "{}"


class RemoteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = Core(connect(":memory:"))
        self.addCleanup(self.core.conn.close)
        self.boss: Principal = admin()
        self.rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER,
                                               aliases=[ALIAS], status="approved")["id"])
        self.leaky = int(self.core.create_riddle(self.boss, language="en", text=LEAKY, answer=OTHER_ANSWER,
                                                 status="approved", strict=False)["id"])

    def make(self, remote: bool, *replies: object) -> tuple[Ai, Recorder]:
        model = Recorder(*replies)
        return Ai(self.core, model, daily_cap=50.0, model_name="fake", remote=remote), model

    def assertNoTerms(self, prompts: list[str]) -> None:
        self.assertTrue(prompts, "the fake model was never called")
        for prompt in prompts:
            for term in TERMS:
                self.assertNotIn(term, prompt)
                self.assertNotIn(term, leak.normalise(prompt)[0])

    def test_rate_guesses_and_cast_draft_are_refused_before_any_model_call(self) -> None:
        ai, model = self.make(True, {"difficulty": 3}, {"guesses": ["a clock"]}, {"loc": "a hall"})
        with self.assertRaises(Invalid) as rate:
            ai.rate(self.boss, self.rid)
        with self.assertRaises(Invalid) as guesses:
            ai.guesses(self.boss, self.rid)
        with self.assertRaises(Invalid) as cast:
            ai.cast_draft(self.boss, self.rid)
        for caught in (rate, guesses, cast):
            self.assertEqual(str(caught.exception), REFUSAL)
        self.assertEqual(model.prompts, [])

    def test_local_rate_and_guesses_still_send_the_answer(self) -> None:
        ai, model = self.make(False, {"difficulty": 3, "guessable_under_5s": False, "reason": "fair"},
                              {"guesses": ["a clock"]})
        ai.rate(self.boss, self.rid)
        ai.guesses(self.boss, self.rid, 3)
        self.assertIn(ANSWER, model.prompts[0])
        self.assertIn(ANSWER, model.prompts[1])

    def test_local_edit_keeps_the_riddle_text_as_it_is(self) -> None:
        ai, model = self.make(False, {"text": "Not a bell, but a door waits.", "reason": "x"})
        ai.edit(self.boss, self.leaky, "tighten")
        self.assertIn(LEAKY, model.prompts[0])

    def test_edit_sends_no_answer_even_when_the_riddle_text_names_one(self) -> None:
        ai, model = self.make(True, {"text": "A bell waits behind the door.", "reason": "tighter"})
        change = ai.edit(self.boss, self.leaky, "tighten")
        self.assertEqual(change["fields"], {"text": "A bell waits behind the door."})
        self.assertIn("[hidden]", model.prompts[0])
        self.assertNoTerms(model.prompts)

    def test_edit_of_a_selection_sends_no_answer(self) -> None:
        ai, model = self.make(True, {"text": "a bell", "reason": "x"})
        ai.edit(self.boss, self.leaky, "simpler", selection=OTHER_ANSWER)
        self.assertNoTerms(model.prompts)

    def test_translate_sends_no_answer(self) -> None:
        ai, model = self.make(True, {"text": "Hindi ako ang sagot."})
        ai.translate(self.boss, self.leaky, "tl")
        self.assertNoTerms(model.prompts)

    def test_generate_sends_no_answer_in_samples_or_theme(self) -> None:
        ai, model = self.make(True, {"riddles": []})
        ai.generate(self.boss, language="en", count=2, theme=f"a night with {ALIAS}")
        self.assertIn("<existing>", model.prompts[0])
        self.assertNoTerms(model.prompts)

    def test_chat_without_riddle_id_sends_no_answer_even_when_the_user_types_it(self) -> None:
        code = self.core.get_riddle(self.boss, self.leaky)["code"]
        ai, model = self.make(True, {"tool": "get_riddle", "args": {"ref": code}}, {"reply": "no, I will not say"})
        Chat(self.core, ai).send(self.boss, f"Is it {ANSWER}? Or {ALIAS}?")
        self.assertIn("<result>", model.prompts[1])
        self.assertNoTerms(model.prompts)

    def test_chat_with_riddle_id_sends_no_answer_from_the_selected_or_the_typed_text(self) -> None:
        ai, model = self.make(True, {"reply": "I cannot say."})
        Chat(self.core, ai).send(self.boss, f"Tell me about {OTHER_ANSWER}", riddle_id=self.leaky)
        self.assertIn("<riddle>", model.prompts[0])
        self.assertNoTerms(model.prompts)

    def test_chat_search_results_are_redacted_before_they_go_back_to_the_model(self) -> None:
        ai, model = self.make(True, {"tool": "search_riddles", "args": {"q": "door"}}, {"reply": "found one"})
        Chat(self.core, ai).send(self.boss, "find the door riddle")
        self.assertIn("door", model.prompts[1])
        self.assertNoTerms(model.prompts)

    def test_chat_history_sends_no_answer_from_earlier_messages(self) -> None:
        ai, model = self.make(True, {"reply": "first"}, {"reply": "second"})
        chat = Chat(self.core, ai)
        session = int(chat.send(self.boss, f"Is it {ANSWER}?")["session_id"])
        chat.send(self.boss, "And now?", session_id=session)
        self.assertIn("[hidden]", model.prompts[1])
        self.assertNoTerms(model.prompts)

    def test_local_chat_sends_the_user_message_unchanged(self) -> None:
        ai, model = self.make(False, {"reply": "ok"})
        Chat(self.core, ai).send(self.boss, f"Is it {ANSWER}?")
        self.assertIn(ANSWER, model.prompts[0])

    def test_redaction_needs_the_ai_scope(self) -> None:
        with self.assertRaises(Forbidden):
            self.core.redact_for_model(with_scopes("reader", ("riddles:read",)), "text")


if __name__ == "__main__":
    unittest.main()
