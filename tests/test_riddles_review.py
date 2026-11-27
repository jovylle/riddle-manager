"""Fixes from the second security review: the UI token online, the command backend online, slow clients and the
connection cap, the per-token AI cap, the chat probe budget, episode paths, and the trusted client address.
Every answer is a made-up fixture. Servers run on loopback ports chosen by the OS, with an in-memory Core."""
from __future__ import annotations

import io
import json
import os
import http.client
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

from riddles import api, cli, db, mcp
from riddles.ai import OVERALL_CAP_FACTOR, Ai
from riddles.chat import Chat
from riddles.core import WORD_BUDGET_PER_HOUR, Core
from riddles.db import connect
from riddles.models import ALL_SCOPES, Forbidden, RiddleError, admin, with_scopes
from riddles.tokens import TokenStore

ANSWER = "zzfixtureanswerzz"
LINE = "I hum in the dark and nobody sees my face."
PUBLIC = "riddles.example.test"
BAD_TOKEN = "rm_not-a-real-token"

OPEN: list[Core] = []


def tearDownModule() -> None:
    for core in OPEN:
        core.conn.close()


def make_core() -> Core:
    core = Core(connect(":memory:"))
    OPEN.append(core)
    return core


class Scripted:
    """A fake model: replies in order, keeps every prompt."""

    def __init__(self, *replies: object) -> None:
        self.replies = [r if isinstance(r, str) else json.dumps(r) for r in replies]
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else "{}"


class FakeClock:
    """Stands in for time.monotonic in the rate limits. Only moves when a test says so."""

    def __call__(self) -> float:
        return 1000.0


@dataclass(frozen=True)
class Resp:
    status: int
    headers: dict[str, str]
    body: bytes


class HardeningCase(unittest.TestCase):
    """A core with one riddle, an admin token and a server on port 0 (public host name allowed)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "videos").mkdir()
        (self.root / "cast").mkdir()
        self.env = mock.patch.dict(os.environ, {"RIDDLES_HOME": str(self.root / "home")})
        self.env.start()
        self.core = Core(connect(":memory:"))
        self.tokens = TokenStore(self.root / "tokens.json")
        self.boss = self.tokens.create("boss", ALL_SCOPES)[0]
        self.rid = int(self.core.create_riddle(
            admin(), language="en", text=LINE, answer=ANSWER, status="approved", strict=False)["id"])
        self.clock = FakeClock()
        self.servers: list[tuple[Any, threading.Thread]] = []
        self.port = self.start_server()

    def tearDown(self) -> None:
        for server, thread in self.servers:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.core.conn.close()
        self.env.stop()
        self.tmp.cleanup()

    def mcp_hook(self, body: bytes, who: Any) -> tuple[int, bytes]:
        return mcp.handle_http(body, who, self.core, None)

    def start_server(self, **kw: Any) -> int:
        server = api.make_server(
            self.core, self.tokens, None, None, "127.0.0.1", 0, videos_dir=self.root / "videos",
            cast_dir=self.root / "cast", mcp_handler=self.mcp_hook, public_hosts=api.parse_public_hosts(PUBLIC),
            clock=self.clock, **kw)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.servers.append((server, thread))
        return int(server.server_address[1])

    def send(self, method: str, path: str, *, body: Any = None, token: str | None = None,
             headers: dict[str, str] | None = None) -> Resp:
        payload = None if body is None else json.dumps(body).encode("utf-8")
        hdrs: dict[str, str] = {"Content-Type": "application/json"} if payload is not None else {}
        if token is not None:
            hdrs["Authorization"] = f"Bearer {token}"
        hdrs.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            return Resp(resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read())
        finally:
            conn.close()

    def leak_check(self, token: str) -> Resp:
        return self.send("POST", "/api/v1/leak-check", token=token,
                         body={"riddle": self.rid, "text": "a caption with nothing secret in it"})

    def fail_auth(self, times: int) -> None:
        for _ in range(times):
            self.assertEqual(self.send("GET", "/api/v1/me", token=BAD_TOKEN).status, 401)


class CspTests(unittest.TestCase):
    def test_the_csp_blocks_base_tags_and_foreign_form_targets(self) -> None:
        self.assertIn("base-uri 'none'", api.HTML_CSP)
        self.assertIn("form-action 'self'", api.HTML_CSP)


class TrustedClientTests(unittest.TestCase):
    def test_the_header_is_used_only_when_the_peer_is_loopback(self) -> None:
        forwarded = "198.51.100.7"
        self.assertEqual(api._trusted_client("127.0.0.1", forwarded, True), forwarded)
        self.assertEqual(api._trusted_client("::1", forwarded, True), forwarded)
        self.assertEqual(api._trusted_client("203.0.113.9", forwarded, True), "203.0.113.9")
        self.assertEqual(api._trusted_client("127.0.0.1", forwarded, False), "127.0.0.1")
        self.assertEqual(api._trusted_client("127.0.0.1", "not-an-ip", True), "127.0.0.1")
        self.assertEqual(api._trusted_client("203.0.113.9", "not-an-ip", True), "203.0.113.9")


class UiTokenOnEdgeRequestsTests(HardeningCase):
    def setUp(self) -> None:
        super().setUp()
        self.ui_token = self.tokens.issue_ephemeral("ui-admin", ALL_SCOPES)

    def test_the_in_memory_token_works_on_a_plain_local_request(self) -> None:
        self.assertEqual(self.send("GET", "/api/v1/me", token=self.ui_token).status, 200)

    def test_the_in_memory_token_is_refused_when_the_request_came_through_the_edge(self) -> None:
        cases = {
            "access client id": {"CF-Access-Client-Id": "abc.access"},
            "connecting ip": {"CF-Connecting-IP": "198.51.100.7"},
            "public host": {"Host": PUBLIC},
        }
        for name, headers in cases.items():
            with self.subTest(name):
                self.assertEqual(self.send("GET", "/api/v1/me", token=self.ui_token, headers=headers).status, 401)
                self.assertEqual(self.send("GET", "/api/v1/me", token=self.boss, headers=headers).status, 200)

    def test_the_in_memory_token_is_refused_on_mcp_through_the_edge(self) -> None:
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        self.assertEqual(self.send("POST", "/mcp", body=message, token=self.ui_token).status, 200)
        edge = {"CF-Access-Client-Id": "abc.access"}
        self.assertEqual(self.send("POST", "/mcp", body=message, token=self.ui_token, headers=edge).status, 401)


class ServeTokenTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"RIDDLES_HOME": str(Path(self.tmp.name) / "manager")}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("RIDDLES_PUBLIC_HOSTS", "RIDDLES_AI_CMD", "RIDDLES_LLM_BASE", "RIDDLES_LLM_MODEL"):
            os.environ.pop(name, None)

    def serve(self) -> tuple[int, str, TokenStore]:
        """Run `serve` with the server and the backup thread replaced. Returns the code, stdout and the token store."""
        out = io.StringIO()
        seen: list[TokenStore] = []

        def fake_serve(core: Core, tokens: TokenStore, *rest: Any, **kw: Any) -> None:
            seen.append(tokens)

        with mock.patch.object(sys, "stdout", out), mock.patch.object(api, "serve", fake_serve), \
                mock.patch.object(cli, "_daily_backup"):
            code = cli.main(["serve", "--port", "1"])
        return code, out.getvalue(), seen[0]

    def test_local_mode_prints_a_token_that_works(self) -> None:
        code, out, tokens = self.serve()
        self.assertEqual(code, 0)
        token = out.split("#token=", 1)[1].strip()
        who = tokens.verify(token)
        assert who is not None
        self.assertEqual(who.name, "ui-admin")

    def test_public_mode_issues_and_prints_no_token(self) -> None:
        os.environ["RIDDLES_PUBLIC_HOSTS"] = PUBLIC
        code, out, tokens = self.serve()
        self.assertEqual(code, 0)
        self.assertNotIn("#token=", out)
        self.assertIn("riddles token create", out)
        self.assertEqual(tokens._ephemeral, {})


class MakeAiPublicTests(unittest.TestCase):
    def make(self, **env: str) -> Ai | None:
        with mock.patch.dict(os.environ, env, clear=True):
            return cli.make_ai(make_core())

    def test_a_command_backend_is_refused_in_public_mode(self) -> None:
        with self.assertRaisesRegex(RiddleError, "RIDDLES_AI_CMD_LOCAL"):
            self.make(RIDDLES_PUBLIC_HOSTS=PUBLIC, RIDDLES_AI_CMD="cat")

    def test_a_mistyped_endpoint_variable_does_not_fall_back_to_the_command(self) -> None:
        with self.assertRaises(RiddleError):
            self.make(RIDDLES_PUBLIC_HOSTS=PUBLIC, RIDDLES_AI_CMD="cat", RIDDLES_LLM_BSE="https://x.example.test")

    def test_the_owner_can_state_that_the_command_is_local(self) -> None:
        ai = self.make(RIDDLES_PUBLIC_HOSTS=PUBLIC, RIDDLES_AI_CMD="cat", RIDDLES_AI_CMD_LOCAL="1")
        assert ai is not None
        self.assertFalse(ai.remote)

    def test_any_other_value_of_the_switch_does_not_count(self) -> None:
        with self.assertRaises(RiddleError):
            self.make(RIDDLES_PUBLIC_HOSTS=PUBLIC, RIDDLES_AI_CMD="cat", RIDDLES_AI_CMD_LOCAL="yes")

    def test_without_public_hosts_the_command_backend_works_as_before(self) -> None:
        ai = self.make(RIDDLES_AI_CMD="cat")
        assert ai is not None
        self.assertFalse(ai.remote)

    def test_no_command_and_no_endpoint_is_still_none_in_public_mode(self) -> None:
        self.assertIsNone(self.make(RIDDLES_PUBLIC_HOSTS=PUBLIC))


class RawClientCase(HardeningCase):
    """Servers started with small test values and a raw socket for clients that misbehave."""

    @staticmethod
    def connect(port: int, timeout: float = 3.0) -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        return sock

    @staticmethod
    def status_of(sock: socket.socket) -> int:
        """The status of the reply, or 0 if the server closed without one."""
        data = b""
        try:
            while b"\r\n" not in data:
                chunk = sock.recv(1024)
                if not chunk:
                    break
                data += chunk
        except (ConnectionError, TimeoutError):
            return 0
        parts = data.split(b" ", 2)
        return int(parts[1]) if len(parts) > 2 and parts[1].isdigit() else 0

    def head(self, token: str, length: int = 100, path: str = "/api/v1/riddles") -> bytes:
        return (f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                f"Authorization: Bearer {token}\r\nContent-Length: {length}\r\n\r\n").encode("ascii")


class AuthBeforeBodyTests(RawClientCase):
    def test_a_bad_token_gets_401_without_the_body_being_sent(self) -> None:
        started = time.monotonic()
        with self.connect(self.port) as sock:
            sock.sendall(self.head("rm_not-a-real-token"))  # announces 100 bytes and never sends them
            self.assertEqual(self.status_of(sock), 401)
        self.assertLess(time.monotonic() - started, 2.5)

    def test_a_locked_out_address_gets_429_without_the_body_being_sent(self) -> None:
        self.fail_auth(api.AUTH_FAILURE_LIMIT)
        with self.connect(self.port) as sock:
            sock.sendall(self.head(self.boss))
            self.assertEqual(self.status_of(sock), 429)

    def test_a_token_over_its_limit_gets_429_without_the_body_being_sent(self) -> None:
        for _ in range(api.LEAK_RATE_LIMIT):
            self.assertEqual(self.leak_check(self.boss).status, 200)
        with self.connect(self.port) as sock:
            sock.sendall(self.head(self.boss, path="/api/v1/leak-check"))
            self.assertEqual(self.status_of(sock), 429)

    def test_a_mcp_call_with_a_bad_token_gets_401_without_the_body_being_sent(self) -> None:
        with self.connect(self.port) as sock:
            sock.sendall(self.head("rm_not-a-real-token", path="/mcp"))
            self.assertEqual(self.status_of(sock), 401)

    def test_an_allowed_caller_still_gets_its_answer_after_sending_the_body(self) -> None:
        body = json.dumps({"language": "en", "text": "A line about a quiet well."}).encode("utf-8")
        with self.connect(self.port) as sock:
            sock.sendall(self.head(self.boss, len(body)) + body)
            self.assertEqual(self.status_of(sock), 201)


class NoBodyRouteTests(RawClientCase):
    """Routes that take no body (and need no token) must not read one: slow bodies could fill the connection cap."""

    def request(self, path: str, extra: str) -> int:
        port = self.start_server(request_deadline=20.0)  # long: a read of the announced body would hang past the socket
        with self.connect(port, timeout=3.0) as sock:
            sock.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n{extra}\r\n".encode("ascii"))  # no body follows
            return self.status_of(sock)

    def test_an_open_route_refuses_a_body_before_reading_it(self) -> None:
        for path in ("/healthz", "/", "/ui/app.js", "/mcp"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path, "Content-Length: 1000000\r\n"), 400)
                self.assertEqual(self.request(path, "Content-Length: 1\r\n"), 400)

    def test_any_transfer_encoding_is_refused_on_an_open_route(self) -> None:
        self.assertEqual(self.request("/healthz", "Transfer-Encoding: chunked\r\n"), 400)

    def test_an_authenticated_route_without_a_body_refuses_one_too(self) -> None:
        extra = f"Authorization: Bearer {self.boss}\r\nContent-Length: 1000000\r\n"
        self.assertEqual(self.request("/api/v1/me", extra), 400)

    def test_a_zero_length_or_no_length_is_fine(self) -> None:
        self.assertEqual(self.request("/healthz", "Content-Length: 0\r\n"), 200)
        self.assertEqual(self.request("/healthz", ""), 200)


class DeadlineTests(RawClientCase):
    def test_a_body_that_never_arrives_gets_408_at_the_deadline(self) -> None:
        port = self.start_server(request_deadline=0.5)
        started = time.monotonic()
        with self.connect(port, timeout=5.0) as sock:
            sock.sendall(self.head(self.boss))  # valid token, then silence
            self.assertEqual(self.status_of(sock), 408)
        self.assertLess(time.monotonic() - started, 3.0)

    def trickle(self, sock: socket.socket, payload: bytes, limit: float = 6.0) -> bool:
        """Send `payload` one byte at a time, 0.1 s apart. True if the server ended the connection within `limit`."""
        started = time.monotonic()
        sock.settimeout(0.1)
        for byte in payload:
            if time.monotonic() - started > limit:
                return False
            try:
                sock.sendall(bytes([byte]))
                sock.recv(4096)  # b"" (closed) or a reply such as 408: either way the server is done
                return True
            except TimeoutError:
                continue
            except OSError:
                return True
        return False

    def test_a_client_that_trickles_the_body_is_cut_off_at_the_deadline(self) -> None:
        port = self.start_server(request_deadline=0.6)
        started = time.monotonic()
        with self.connect(port, timeout=5.0) as sock:
            sock.sendall(self.head(self.boss, length=1000))
            self.assertTrue(self.trickle(sock, b" " * 200))
        self.assertLess(time.monotonic() - started, 3.0)

    def test_a_request_line_sent_one_byte_at_a_time_is_dropped_at_the_deadline(self) -> None:
        port = self.start_server(request_deadline=0.6)
        started = time.monotonic()
        with self.connect(port, timeout=5.0) as sock:
            self.assertTrue(self.trickle(sock, b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Pad: " + b"a" * 200))
        self.assertLess(time.monotonic() - started, 3.0)

    def test_a_normal_request_is_unaffected_by_a_short_deadline(self) -> None:
        port = self.start_server(request_deadline=2.0)
        with self.connect(port) as sock:
            sock.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            self.assertEqual(self.status_of(sock), 200)


class ConnectionCapTests(RawClientCase):
    def probe(self, port: int) -> int:
        with self.connect(port) as sock:
            sock.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            return self.status_of(sock)

    def wait_for_busy(self, port: int) -> bool:
        for _ in range(60):
            if self.probe(port) == 503:
                return True
            time.sleep(0.05)
        return False

    def test_connections_over_the_cap_get_503_and_a_slot_is_freed_when_one_closes(self) -> None:
        port = self.start_server(max_connections=2)
        held = [self.connect(port), self.connect(port)]
        for sock in held:
            sock.sendall(b"GET /heal")  # half a request: the handler thread waits for the rest
        try:
            self.assertTrue(self.wait_for_busy(port))
            body_ok = self.connect(port)
            body_ok.sendall(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            data = body_ok.recv(4096)
            body_ok.close()
            self.assertIn(b"too many connections", data)
        finally:
            for sock in held:
                sock.close()
        for _ in range(60):  # the handler threads notice the closed sockets and give their slots back
            if self.probe(port) == 200:
                break
            time.sleep(0.05)
        self.assertEqual(self.probe(port), 200)

    def test_the_default_cap_is_larger_than_a_handful(self) -> None:
        self.assertGreaterEqual(api.MAX_CONNECTIONS, 32)


class AiCapPerTokenTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.ai = Ai(self.core, Scripted(*[{"reply": "ok"}] * 20), daily_cap=1.0, model_name="fake")
        self.ann = with_scopes("ann", ("riddles:read", "ai:use"))
        self.bob = with_scopes("bob", ("riddles:read", "ai:use"))

    def test_one_token_reaching_its_cap_does_not_lock_the_others_out(self) -> None:
        self.core.record_ai_run("earlier", "fake", 1000, 1.0, "ann")
        with self.assertRaisesRegex(Forbidden, "this token's daily AI cap"):
            self.ai.ask(self.ann, "chat", "hello")
        self.assertEqual(self.ai.ask(self.bob, "chat", "hello"), json.dumps({"reply": "ok"}))

    def test_a_call_is_recorded_against_the_caller(self) -> None:
        self.ai.ask(self.bob, "chat", "hello")
        self.assertGreaterEqual(self.core.ai_spend_today("bob"), 0.0)
        row = self.core.conn.execute("SELECT principal FROM ai_run").fetchone()
        self.assertEqual(row["principal"], "bob")
        self.assertEqual(self.core.ai_spend_today("ann"), 0.0)

    def test_all_tokens_together_stop_at_five_times_the_cap(self) -> None:
        self.assertEqual(OVERALL_CAP_FACTOR, 5.0)
        for i in range(5):
            self.core.record_ai_run("earlier", "fake", 1000, 1.0, f"t{i}")
        with self.assertRaisesRegex(Forbidden, "overall daily AI cap"):
            self.ai.ask(self.bob, "chat", "hello")

    def test_old_rows_go_to_admin_in_the_migration(self) -> None:
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        for number, script in enumerate(db.MIGRATIONS[:4], start=1):
            for statement in script.split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {number}")
        conn.execute("INSERT INTO ai_run (feature, model, tokens, cost, created_at) VALUES ('x', 'm', 1, 0.5, 't')")
        db.migrate(conn)
        self.assertEqual(conn.execute("SELECT principal FROM ai_run").fetchone()["principal"], "admin")
        self.assertEqual(db.migrate(conn), len(db.MIGRATIONS))


class ChatBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.core.create_riddle(admin(), language="en", text=LINE, answer=ANSWER, status="approved")
        self.model = Scripted(*[{"reply": "ok"}] * (WORD_BUDGET_PER_HOUR * 3))
        self.chat = Chat(self.core, Ai(self.core, self.model, daily_cap=1000.0, model_name="fake"))
        self.ann = with_scopes("ann", ("riddles:read", "ai:use"))

    def test_chat_messages_share_the_hourly_probe_budget(self) -> None:
        for i in range(WORD_BUDGET_PER_HOUR // 2):  # a one-word message and its one-word reply are two units
            self.chat.send(self.ann, f"m{i}")
        before = len(self.model.prompts)
        with self.assertRaises(Forbidden):
            self.chat.send(self.ann, f"is it {ANSWER}?")
        self.assertEqual(len(self.model.prompts), before)  # refused before the model was called
        with self.assertRaises(Forbidden):  # the same budget as check_text
            self.core.check_text(self.ann, "E01", "a caption")

    def test_a_probe_spent_elsewhere_counts_against_chat(self) -> None:
        for i in range(WORD_BUDGET_PER_HOUR):
            self.core.check_text(self.ann, "E01", f"c{i}")
        with self.assertRaises(Forbidden):
            self.chat.send(self.ann, "hello")

    def test_the_owner_token_is_exempt(self) -> None:
        for i in range(WORD_BUDGET_PER_HOUR + 5):
            self.chat.send(admin(), f"message {i}")

    def test_another_token_has_its_own_budget(self) -> None:
        for i in range(WORD_BUDGET_PER_HOUR // 2):
            self.chat.send(self.ann, f"m{i}")
        bob = with_scopes("bob", ("riddles:read", "ai:use"))
        self.chat.send(bob, "hello")


class EpisodePresentationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.core = make_core()
        self.boss = admin()
        self.rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER)["id"])
        self.reader = with_scopes("reader", ("riddles:read",))
        self.recorder = with_scopes("recorder", ("riddles:read", "episodes:write"))
        self.core.record_episode(self.boss, self.rid, "1", project_slug=f"{ANSWER}-ep1",
                                 folder_path=f"/videos/{ANSWER}-ep1", final_path=f"/videos/{ANSWER}-ep1/final.mp4",
                                 flow_account="main")

    def test_the_slug_and_the_paths_are_hidden_from_a_caller_without_answers_read(self) -> None:
        for rows in (self.core.episodes(self.reader, self.rid), self.core.episodes(self.reader)):
            self.assertEqual(len(rows), 1)
            for field in ("project_slug", "folder_path", "final_path"):
                self.assertNotIn(ANSWER, rows[0][field])
            self.assertEqual(rows[0]["flow_account"], "main")
            self.assertEqual(rows[0]["number"], "1")

    def test_the_owner_sees_them_as_stored(self) -> None:
        row = self.core.episodes(self.boss, self.rid)[0]
        self.assertEqual(row["folder_path"], f"/videos/{ANSWER}-ep1")
        self.assertEqual(row["project_slug"], f"{ANSWER}-ep1")

    def test_what_record_episode_returns_is_hidden_too(self) -> None:
        row = self.core.record_episode(self.recorder, self.rid, "1", flow_account="second")
        self.assertEqual(row["flow_account"], "second")
        self.assertNotIn(ANSWER, json.dumps(row))
