"""The Messages API backend, its env wiring in make_ai, and the redaction check. Keys are fake; the server is local."""
import json
import os
import tempfile
import threading
import unittest
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from riddles import leak
from riddles.ai import Ai
from riddles.backend import messages_backend
from riddles.chat import Chat
from riddles.cli import make_ai
from riddles.core import Core
from riddles.db import connect
from riddles.models import RiddleError, admin

FAKE_KEY = "test-key-not-real"
ANSWER = "zzfixtureanswerzz"
ALIAS = "zzfixture"
LINE = "I hum in the dark and nobody sees my face."


@dataclass
class Seen:
    path: str
    headers: dict[str, str]
    body: bytes


class FakeProvider:
    """A local HTTP server. It records each POST and answers with a fixed status, body and optional Location."""

    def __init__(self, status: int = 200, body: bytes = b"", location: str = "") -> None:
        self.status, self.body, self.location = status, body, location
        self.seen: list[Seen] = []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                headers = {k.lower(): v for k, v in self.headers.items()}
                provider.seen.append(Seen(self.path, headers, self.rfile.read(length)))
                self.send_response(provider.status)
                if provider.location:
                    self.send_header("Location", provider.location)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(provider.body)))
                self.end_headers()
                self.wfile.write(provider.body)

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def url(self, path: str = "") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def reply_body(text: str) -> bytes:
    return json.dumps({"content": [{"type": "text", "text": text}]}).encode("utf-8")


def llm_env(base: str, **extra: str) -> dict[str, str]:
    """A complete HTTP-backend environment. Other AI variables are cleared by the caller."""
    env = {"RIDDLES_LLM_BASE": base, "RIDDLES_LLM_MODEL": "model-cheap", "RIDDLES_LLM_KEY": FAKE_KEY,
           "RIDDLES_LLM_HOSTS": "llm.example.test"}
    env.update(extra)
    return env


class BackendTests(unittest.TestCase):
    def provider(self, status: int = 200, body: bytes = b"", location: str = "") -> FakeProvider:
        fake = FakeProvider(status, body, location)
        self.addCleanup(fake.close)
        return fake

    def test_success_posts_the_messages_body_and_joins_text_blocks(self) -> None:
        reply = {"content": [{"type": "text", "text": "Hello "}, {"type": "thinking", "text": "hidden"},
                             {"type": "text", "text": "world"}]}
        fake = self.provider(body=json.dumps(reply).encode("utf-8"))
        backend = messages_backend(fake.url("/anthropic"), "model-x", FAKE_KEY, frozenset(), timeout=5, max_tokens=64)
        self.assertEqual(backend("Riddle?"), "Hello world")
        seen = fake.seen[0]
        self.assertEqual(seen.path, "/anthropic/v1/messages")
        self.assertEqual(seen.headers["x-api-key"], FAKE_KEY)
        self.assertEqual(seen.headers["anthropic-version"], "2023-06-01")
        self.assertEqual(seen.headers["content-type"], "application/json")
        self.assertEqual(json.loads(seen.body), {"model": "model-x", "max_tokens": 64,
                                                 "messages": [{"role": "user", "content": "Riddle?"}]})

    def test_remote_host_needs_https(self) -> None:
        with self.assertRaises(ValueError):
            messages_backend("http://llm.example.test/anthropic", "m", FAKE_KEY, frozenset({"llm.example.test"}))

    def test_remote_host_must_be_on_the_allow_list(self) -> None:
        with self.assertRaises(ValueError):
            messages_backend("https://llm.example.test/anthropic", "m", FAKE_KEY, frozenset({"other.example.test"}))
        self.assertTrue(callable(messages_backend("https://llm.example.test/anthropic", "m", FAKE_KEY,
                                                  frozenset({"llm.example.test"}))))

    def test_userinfo_query_and_fragment_are_refused(self) -> None:
        for base in ("https://user:pw@llm.example.test/anthropic", "https://llm.example.test/anthropic?x=1",
                     "https://llm.example.test/anthropic#frag", "https://llm.example.test/anthropic?"):
            with self.subTest(base=base), self.assertRaises(ValueError):
                messages_backend(base, "m", FAKE_KEY, frozenset({"llm.example.test"}))

    def test_redirect_is_refused_and_not_followed(self) -> None:
        fake = self.provider(status=302, location="/elsewhere")
        backend = messages_backend(fake.url("/anthropic"), "m", FAKE_KEY, frozenset())
        with self.assertRaises(RuntimeError) as caught:
            backend("hi")
        self.assertIn("redirect", str(caught.exception))
        self.assertEqual(len(fake.seen), 1)

    def test_oversized_reply_is_refused(self) -> None:
        fake = self.provider(body=b"x" * (1024 * 1024 + 1))
        backend = messages_backend(fake.url("/anthropic"), "m", FAKE_KEY, frozenset())
        with self.assertRaisesRegex(RuntimeError, "larger than 1 MiB"):
            backend("hi")

    def test_provider_error_does_not_leak_the_key_or_the_prompt(self) -> None:
        error = {"error": {"message": f"invalid key {FAKE_KEY} for this account"}}
        fake = self.provider(status=401, body=json.dumps(error).encode("utf-8"))
        backend = messages_backend(fake.url("/anthropic"), "m", FAKE_KEY, frozenset())
        with self.assertRaises(RuntimeError) as caught:
            backend("secret-prompt-text")
        text = str(caught.exception)
        self.assertIn("HTTP 401", text)
        self.assertNotIn(FAKE_KEY, text)
        self.assertNotIn("secret-prompt-text", text)
        self.assertNotIn(FAKE_KEY, repr(caught.exception))

    def test_unreachable_provider_gives_a_short_message(self) -> None:
        probe = self.provider()
        port = probe.port
        probe.close()
        backend = messages_backend(f"http://127.0.0.1:{port}/anthropic", "m", FAKE_KEY, frozenset(), timeout=2)
        with self.assertRaises(RuntimeError) as caught:
            backend("hi")
        self.assertEqual(str(caught.exception), "cannot reach the model provider")

    def test_user_agent_is_riddle_manager_not_urllib(self) -> None:
        fake = self.provider(body=reply_body("ok"))
        messages_backend(fake.url("/anthropic"), "m", FAKE_KEY, frozenset())("hi")
        self.assertEqual(fake.seen[0].headers["user-agent"], "riddle-manager/1")

    def test_session_header_is_stable_per_backend_and_differs_between_backends(self) -> None:
        fake = self.provider(body=reply_body("ok"))
        first, second = (messages_backend(fake.url("/anthropic"), "m", FAKE_KEY, frozenset(),
                                          session_header="x-opencode-session") for _ in range(2))
        first("one")
        first("two")
        second("three")
        ids = [seen.headers["x-opencode-session"] for seen in fake.seen]
        self.assertTrue(ids[0].startswith("rm-"))
        self.assertEqual(ids[0], ids[1])
        self.assertNotEqual(ids[0], ids[2])

    def test_no_session_header_is_sent_without_a_session_header_name(self) -> None:
        fake = self.provider(body=reply_body("ok"))
        messages_backend(fake.url("/anthropic"), "m", FAKE_KEY, frozenset())("hi")
        self.assertNotIn("x-opencode-session", fake.seen[0].headers)

    def test_invalid_session_header_name_is_refused_without_echoing_it(self) -> None:
        for name in ("x opencode", "x_opencode", "bad:name", "a" * 65, "x-api-key", "User-Agent"):
            with self.subTest(name=name), self.assertRaises(ValueError) as caught:
                messages_backend("https://llm.example.test/anthropic", "m", FAKE_KEY, frozenset({"llm.example.test"}),
                                 session_header=name)
            self.assertNotIn(name, str(caught.exception))

    def test_provider_error_never_shows_the_key_or_the_session_id(self) -> None:
        fake = self.provider(body=reply_body("ok"))
        backend = messages_backend(fake.url("/anthropic"), "m", FAKE_KEY, frozenset(),
                                   session_header="x-opencode-session")
        backend("hi")
        session = fake.seen[0].headers["x-opencode-session"]
        fake.status = 401
        message = f"session {session} with key {FAKE_KEY} was rejected"
        fake.body = json.dumps({"error": {"message": message}}).encode("utf-8")
        with self.assertRaises(RuntimeError) as caught:
            backend("hi")
        text = str(caught.exception)
        self.assertIn("HTTP 401", text)
        self.assertNotIn(session, text)
        self.assertNotIn(FAKE_KEY, text)


class MakeAiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = Core(connect(":memory:"))
        self.addCleanup(self.core.conn.close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeProvider(body=reply_body("ok"))
        self.addCleanup(self.fake.close)

    def test_env_selects_the_http_backend_for_both_tiers(self) -> None:
        env = llm_env(self.fake.url("/anthropic"), RIDDLES_LLM_STRONG_MODEL="model-strong",
                      RIDDLES_AI_CMD="cat")
        with mock.patch.dict(os.environ, env, clear=True):
            ai = make_ai(self.core)
        assert ai is not None
        self.assertEqual(ai.ask(admin(), "test", "first"), "ok")
        self.assertEqual(ai.ask(admin(), "test", "second", tier="strong"), "ok")
        self.assertEqual([json.loads(s.body)["model"] for s in self.fake.seen], ["model-cheap", "model-strong"])
        self.assertEqual(ai.model_name, "model-cheap")
        self.assertTrue(ai.remote)

    def test_strong_tier_uses_the_cheap_model_when_no_strong_model_is_set(self) -> None:
        with mock.patch.dict(os.environ, llm_env(self.fake.url("/anthropic")), clear=True):
            ai = make_ai(self.core)
        assert ai is not None
        ai.ask(admin(), "test", "only", tier="strong")
        self.assertEqual(json.loads(self.fake.seen[0].body)["model"], "model-cheap")

    def test_without_llm_env_the_command_backend_is_used(self) -> None:
        with mock.patch.dict(os.environ, {"RIDDLES_AI_CMD": "cat"}, clear=True):
            ai = make_ai(self.core)
        assert ai is not None
        self.assertEqual(ai.ask(admin(), "test", "ping"), "ping")
        self.assertEqual(self.fake.seen, [])
        self.assertFalse(ai.remote)

    def test_no_ai_settings_means_no_ai(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(make_ai(self.core))

    def test_missing_settings_are_refused_with_a_riddle_error(self) -> None:
        base = self.fake.url("/anthropic")
        cases = {
            "no key": llm_env(base, RIDDLES_LLM_KEY=""),
            "no hosts": llm_env(base, RIDDLES_LLM_HOSTS=" , "),
            "no model": {"RIDDLES_LLM_BASE": base, "RIDDLES_LLM_KEY": FAKE_KEY,
                         "RIDDLES_LLM_HOSTS": "llm.example.test"},
            "host not allowed": llm_env("https://other.example.test/anthropic"),
        }
        for name, env in cases.items():
            with self.subTest(case=name), mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(RiddleError) as caught:
                    make_ai(self.core)
                self.assertNotIn(FAKE_KEY, str(caught.exception))

    def test_session_header_env_is_sent_with_one_id_on_every_call(self) -> None:
        env = llm_env(self.fake.url("/anthropic"), RIDDLES_LLM_SESSION_HEADER="x-opencode-session")
        with mock.patch.dict(os.environ, env, clear=True):
            ai = make_ai(self.core)
        assert ai is not None
        ai.ask(admin(), "test", "first")
        ai.ask(admin(), "test", "second")
        ids = [seen.headers["x-opencode-session"] for seen in self.fake.seen]
        self.assertEqual(len(ids), 2)
        self.assertTrue(ids[0].startswith("rm-"))
        self.assertEqual(ids[0], ids[1])

    def test_session_header_is_not_sent_when_the_env_var_is_unset_or_empty(self) -> None:
        for extra in ({}, {"RIDDLES_LLM_SESSION_HEADER": ""}):
            with self.subTest(extra=extra), mock.patch.dict(os.environ, llm_env(self.fake.url("/anthropic"), **extra),
                                                            clear=True):
                ai = make_ai(self.core)
            assert ai is not None
            ai.ask(admin(), "test", "ping")
            self.assertNotIn("x-opencode-session", self.fake.seen[-1].headers)

    def test_invalid_session_header_env_is_a_riddle_error(self) -> None:
        env = llm_env(self.fake.url("/anthropic"), RIDDLES_LLM_SESSION_HEADER="x opencode")
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(RiddleError, "RIDDLES_LLM_SESSION_HEADER") as caught:
                make_ai(self.core)
        self.assertNotIn("x opencode", str(caught.exception))

    def test_remote_base_on_an_allowed_host_is_accepted(self) -> None:
        env = llm_env("https://LLM.example.test/anthropic", RIDDLES_LLM_HOSTS=" LLM.example.test , ")
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNotNone(make_ai(self.core))

    def test_key_file_mode_644_is_refused_and_600_is_accepted_stripped(self) -> None:
        key_file = Path(self.tmp.name) / "llm.key"
        key_file.write_text(FAKE_KEY + "\n", encoding="utf-8")
        env = llm_env(self.fake.url("/anthropic"), RIDDLES_LLM_KEY_FILE=str(key_file))
        del env["RIDDLES_LLM_KEY"]
        os.chmod(key_file, 0o644)
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(RiddleError, "mode 600"):
                make_ai(self.core)
        os.chmod(key_file, 0o600)
        with mock.patch.dict(os.environ, env, clear=True):
            ai = make_ai(self.core)
        assert ai is not None
        ai.ask(admin(), "test", "ping")
        self.assertEqual(self.fake.seen[0].headers["x-api-key"], FAKE_KEY)


class RedactionTests(unittest.TestCase):
    def test_chat_and_edit_never_send_the_answer_or_its_alias(self) -> None:
        fake = FakeProvider(body=reply_body(json.dumps(
            {"reply": "It hums in the dark.", "text": "I hum in the dark. Nobody sees my face.", "reason": "tighter"})))
        self.addCleanup(fake.close)
        core = Core(connect(":memory:"))
        self.addCleanup(core.conn.close)
        boss = admin()
        rid = int(core.create_riddle(boss, language="en", text=LINE, answer=ANSWER, aliases=[ALIAS],
                                     status="approved")["id"])
        ai = Ai(core, messages_backend(fake.url("/anthropic"), "model-cheap", FAKE_KEY, frozenset()),
                daily_cap=50.0, model_name="model-cheap", remote=True)
        Chat(core, ai).send(boss, "What is this riddle about?", riddle_id=rid)
        ai.edit(boss, rid, "tighten")
        self.assertEqual(len(fake.seen), 2)
        for seen in fake.seen:
            body = seen.body.decode("utf-8")
            for term in (ANSWER, ALIAS):
                self.assertNotIn(term, body.lower())
                self.assertNotIn(term, leak.normalise(body)[0])
