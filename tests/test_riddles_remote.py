"""RemoteCore, RemoteAi and fetch_principal: MCP over HTTP with no database. Every answer here is made up."""
import http.server
import json
import os
import socket
import tempfile
import threading
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

from riddles.api import make_server
from riddles.core import Core
from riddles.db import connect
from riddles.mcp import McpServer
from riddles.models import (
    ALL_SCOPES,
    VIDEO_THREAD_SCOPES,
    Conflict,
    Forbidden,
    Invalid,
    NotFound,
    Principal,
    RiddleError,
    admin,
)
from riddles.remote import REMOTE_HOSTS_ENV, RemoteAi, RemoteCore, fetch_principal
from riddles.tokens import TokenStore

ANSWER = "zorbulon"
ALIAS = "zorb"
LINE = "I hum in the dark and nobody sees my face."
NEW_ANSWER = "quorvane"
NEW_LINE = "I wait under the stairs for the careless foot."
TOKEN = "rmt_made_up_token_0123456789"
UNREACHABLE = "cannot reach the Riddle Manager server"
READ_TOOLS = {"list_riddles", "get_riddle", "next_riddle", "get_cast", "get_prompt_safe_riddle", "find_duplicates",
              "check_text_for_leaks", "list_episodes"}
EPISODE_TOOLS = {"record_episode", "mark_posted"}
ERROR_CODES = (401, 403, 404, 409, 422, 500)
REDIRECT = 302


# ---- helpers ----------------------------------------------------------------------------------

def call(server: McpServer, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": name, "arguments": arguments or {}}})
    assert reply is not None
    result: dict[str, Any] = reply["result"]
    return result


def text_of(result: dict[str, Any]) -> str:
    text: str = result["content"][0]["text"]
    return text


def payload(result: dict[str, Any]) -> Any:
    return json.loads(text_of(result))


def listed(server: McpServer) -> set[str]:
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert reply is not None
    return {tool["name"] for tool in reply["result"]["tools"]}


def forged(*scopes: str) -> Principal:
    """A principal the server never issued. Only used where the token, not the principal, is under test."""
    return Principal("forged", frozenset(scopes))


# ---- a recording HTTP server: sees every request the client makes ------------------------------

@dataclass(frozen=True)
class Seen:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes


def make_recorder() -> tuple[http.server.ThreadingHTTPServer, list[Seen]]:
    seen: list[Seen] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _respond(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            seen.append(Seen(self.command, self.path, dict(self.headers.items()), body))
            segment = self.path.rstrip("/").rsplit("/", 1)[-1]
            code = int(segment) if segment.isdigit() else 200
            if code == REDIRECT:
                self._send(REDIRECT, b"", "/api/v1/riddles/1")
            elif code in ERROR_CODES:
                error = {"error": {"code": "made_up", "message": "the server said no"}}
                self._send(code, json.dumps(error).encode("utf-8"), None)
            elif self.path.endswith("/me"):
                self._send(200, b'{"name": "recorded", "scopes": ["riddles:read"]}', None)
            elif (self.command == "GET" and self.path.endswith("/episodes")) or self.path.endswith(
                    ("/find-duplicates", "/ai/generate")):
                self._send(200, b"[]", None)
            else:
                self._send(200, b'{"ok": true}', None)

        def _send(self, code: int, payload_bytes: bytes, location: str | None) -> None:
            self.send_response(code)
            if location is not None:
                self.send_header("Location", location)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload_bytes)))
            self.end_headers()
            self.wfile.write(payload_bytes)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _respond

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

    return http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler), seen


class RecordingCase(unittest.TestCase):
    def setUp(self) -> None:
        self.server, self.seen = make_recorder()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.boss = admin()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class RecordingTests(RecordingCase):
    def test_token_travels_only_in_the_authorization_header(self) -> None:
        core = RemoteCore(self.base, TOKEN)
        boss = self.boss
        core.get_riddle(boss, "E01")
        core.next_riddle(boss, "en", "approved")
        core.list_riddles(boss, language="en", q="dark", limit=5)
        core.get_cast(boss, 5)
        core.set_cast(boss, 5, {"loc": "attic"})
        core.prompt_export(boss, 5)
        core.find_duplicates(boss, LINE)
        core.check_text(boss, 5, LINE)
        core.create_riddle(boss, language="en", text=LINE, answer=ANSWER, aliases=[ALIAS])
        core.update_riddle(boss, 5, {"notes": "n"})
        core.set_status(boss, 5, "approved")
        core.record_episode(boss, 5, "1", project_slug="demo")
        core.mark_posted(boss, 5, "1", "tiktok", "2026-11-27T10:00:00Z")
        core.episodes(boss, 5)
        fetch_principal(self.base, TOKEN)
        RemoteAi(self.base, TOKEN).edit(boss, 5, "tighten")
        RemoteAi(self.base, TOKEN).generate(boss, language="en", count=2)

        self.assertEqual(len(self.seen), 17)
        for request in self.seen:
            self.assertEqual(request.headers.get("Authorization"), f"Bearer {TOKEN}")
            self.assertNotIn(TOKEN, request.path)
            self.assertNotIn(TOKEN.encode("utf-8"), request.body)
            for name, value in request.headers.items():
                if name.lower() != "authorization":
                    self.assertNotIn(TOKEN, value)

    def test_error_status_maps_to_the_matching_riddle_error(self) -> None:
        expected = {401: Forbidden, 403: Forbidden, 404: NotFound, 409: Conflict, 422: Invalid, 500: RiddleError}
        for code, cls in expected.items():
            with self.subTest(status=code):
                with self.assertRaises(RiddleError) as ctx:
                    RemoteCore(self.base, TOKEN).get_riddle(self.boss, code)
                self.assertIs(type(ctx.exception), cls)
                message = "invalid token" if code == 401 else "the server said no"
                self.assertEqual(str(ctx.exception), message)
                self.assertNotIn(TOKEN, str(ctx.exception))

    def test_redirect_is_refused_and_not_followed(self) -> None:
        with self.assertRaises(RiddleError) as ctx:
            RemoteCore(self.base, TOKEN).get_riddle(self.boss, REDIRECT)
        self.assertIs(type(ctx.exception), RiddleError)
        self.assertEqual([request.path for request in self.seen], [f"/api/v1/riddles/{REDIRECT}"])

    def test_path_parts_are_url_quoted(self) -> None:
        RemoteCore(self.base, TOKEN).get_riddle(self.boss, "E 01/x?y")
        self.assertEqual(self.seen[-1].path, "/api/v1/riddles/E%2001%2Fx%3Fy")


class LoopbackTests(unittest.TestCase):
    def setUp(self) -> None:
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(REMOTE_HOSTS_ENV, None)

    def test_non_loopback_base_urls_are_refused_without_the_list(self) -> None:
        for url in ("http://example.com", "http://10.0.0.5:8080", "https://riddles.example.test",
                    "http://127.0.0.1:8080/api/v1", "ftp://127.0.0.1", "https://", "127.0.0.1:9"):
            with self.subTest(url=url), self.assertRaises(Invalid):
                RemoteCore(url, TOKEN)
            with self.subTest(url=url), self.assertRaises(Invalid):
                RemoteAi(url, TOKEN)

    def test_loopback_base_urls_are_allowed(self) -> None:
        for url in ("http://127.0.0.1:9", "http://localhost:9", "http://[::1]:9", "http://127.0.0.1:9/",
                    "https://127.0.0.1:9", "https://localhost:9", "https://[::1]:9"):
            with self.subTest(url=url):
                RemoteCore(url, TOKEN)

    def test_https_host_not_in_the_list_is_refused(self) -> None:
        os.environ[REMOTE_HOSTS_ENV] = "other.example.test"
        with self.assertRaises(Invalid):
            RemoteCore("https://riddles.example.test", TOKEN)
        with self.assertRaises(Invalid):
            RemoteAi("https://riddles.example.test", TOKEN)

    def test_https_listed_host_is_accepted(self) -> None:
        # Only the client is built here. Construction makes no network call.
        os.environ[REMOTE_HOSTS_ENV] = "other.example.test,riddles.example.test"
        RemoteCore("https://riddles.example.test", TOKEN)
        RemoteAi("https://riddles.example.test:8443/", TOKEN)

    def test_http_to_a_non_loopback_host_is_refused_even_if_listed(self) -> None:
        os.environ[REMOTE_HOSTS_ENV] = "riddles.example.test"
        with self.assertRaises(Invalid):
            RemoteCore("http://riddles.example.test", TOKEN)
        with self.assertRaises(Invalid):
            RemoteAi("http://riddles.example.test:8080", TOKEN)

    def test_userinfo_is_refused_and_never_echoed(self) -> None:
        os.environ[REMOTE_HOSTS_ENV] = "riddles.example.test"
        for url in ("https://user:hunter2pass@riddles.example.test", "https://user@riddles.example.test",
                    "https://:hunter2pass@riddles.example.test", "http://user:hunter2pass@127.0.0.1:9",
                    "http://127.0.0.1@example.com"):
            with self.subTest(url=url), self.assertRaises(Invalid) as ctx:
                RemoteCore(url, TOKEN)
            self.assertNotIn("hunter2pass", str(ctx.exception))

    def test_host_match_is_case_insensitive(self) -> None:
        os.environ[REMOTE_HOSTS_ENV] = "Riddles.Example.TEST"
        RemoteCore("https://RIDDLES.example.test", TOKEN)
        RemoteCore("https://riddles.example.test", TOKEN)

    def test_empty_and_whitespace_list_entries_are_ignored(self) -> None:
        os.environ[REMOTE_HOSTS_ENV] = " , ,riddles.example.test, "
        RemoteCore("https://riddles.example.test", TOKEN)
        with self.assertRaises(Invalid):
            RemoteCore("https://other.example.test", TOKEN)
        os.environ[REMOTE_HOSTS_ENV] = " , ,"
        with self.assertRaises(Invalid):
            RemoteCore("https://riddles.example.test", TOKEN)

    def test_list_entries_are_exact_hosts_not_wildcards(self) -> None:
        os.environ[REMOTE_HOSTS_ENV] = "*.example.test,example.test"
        for url in ("https://riddles.example.test", "https://sub.example.test", "https://a.example.test"):
            with self.subTest(url=url), self.assertRaises(Invalid):
                RemoteCore(url, TOKEN)
        RemoteCore("https://example.test", TOKEN)


# ---- a live REST server with an in-memory database --------------------------------------------

class LiveCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "videos").mkdir()
        (root / "cast").mkdir()
        self.env = mock.patch.dict(os.environ, {"RIDDLES_HOME": str(root / "home")})
        self.env.start()
        self.core = Core(connect(":memory:"))
        self.rid = int(self.core.create_riddle(
            admin(), language="en", text=LINE, answer=ANSWER, aliases=[ALIAS], tags=["dark"],
            notes=f"the answer is {ANSWER}", theme=f"{ANSWER} nights", status="approved", strict=False)["id"])
        self.tokens = TokenStore(root / "tokens.json")
        self.admin_token = self.tokens.issue_ephemeral("boss", ALL_SCOPES)
        self.thread_token, _ = self.tokens.create("video-thread", VIDEO_THREAD_SCOPES)
        self.server = make_server(self.core, self.tokens, None, None, "127.0.0.1", 0, root / "videos", root / "cast")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.core.conn.close()
        self.env.stop()
        self.tmp.cleanup()

    def video_server(self) -> McpServer:
        principal = fetch_principal(self.base, self.thread_token)
        return McpServer(RemoteCore(self.base, self.thread_token), principal, RemoteAi(self.base, self.thread_token))

    def admin_server(self) -> McpServer:
        principal = fetch_principal(self.base, self.admin_token)
        return McpServer(RemoteCore(self.base, self.admin_token), principal, RemoteAi(self.base, self.admin_token))


class LiveMcpTests(LiveCase):
    def test_fetch_principal_reports_the_token_scopes(self) -> None:
        principal = fetch_principal(self.base, self.thread_token)
        self.assertEqual(principal.name, "video-thread")
        self.assertEqual(principal.scopes, frozenset(VIDEO_THREAD_SCOPES))

    def test_video_thread_sees_only_read_and_episode_tools(self) -> None:
        self.assertEqual(listed(self.video_server()), READ_TOOLS | EPISODE_TOOLS)

    def test_video_thread_pipeline_runs_over_http(self) -> None:
        server = self.video_server()
        nxt = call(server, "next_riddle", {"language": "en"})
        self.assertFalse(nxt["isError"])
        self.assertEqual(payload(nxt)["riddle"]["id"], self.rid)
        self.assertFalse(call(server, "get_prompt_safe_riddle", {"ref": self.rid})["isError"])
        leaks = call(server, "check_text_for_leaks", {"ref": self.rid, "text": "A clean caption about the moon."})
        self.assertTrue(payload(leaks)["ok"])
        self.assertFalse(call(server, "record_episode", {
            "ref": self.rid, "number": "1", "fields": {"project_slug": "demo", "language": "en"}})["isError"])
        posted = {"ref": self.rid, "number": "1", "platforms": "tiktok"}
        self.assertFalse(call(server, "mark_posted", posted)["isError"])
        self.assertEqual(len(payload(call(server, "list_episodes", {"ref": self.rid}))), 1)
        self.assertEqual(self.core.get_riddle(admin(), self.rid)["status"], "used")

    def test_answer_never_appears_in_any_video_thread_reply(self) -> None:
        server = self.video_server()
        results = [
            call(server, "get_riddle", {"ref": self.rid}),
            call(server, "list_riddles", {"q": ANSWER}),
            call(server, "next_riddle", {"language": "en"}),
            call(server, "get_cast", {"ref": self.rid}),
            call(server, "get_prompt_safe_riddle", {"ref": self.rid}),
            call(server, "find_duplicates", {"text": LINE}),
            call(server, "check_text_for_leaks", {"ref": self.rid, "text": f"the word is {ANSWER}"}),
            call(server, "list_episodes", {"ref": self.rid}),
            call(server, "get_answer", {"ref": self.rid}),
        ]
        self.assertTrue(results[-1]["isError"])
        for result in results:
            text = text_of(result)
            self.assertNotIn(ANSWER, text)
            self.assertNotIn(ALIAS, text)

    def test_admin_creates_a_riddle_and_reads_its_answer(self) -> None:
        server = self.admin_server()
        created = payload(call(server, "create_riddle", {"language": "en", "text": NEW_LINE, "answer": NEW_ANSWER}))
        answer = payload(call(server, "get_answer", {"ref": created["id"]}))
        self.assertEqual(answer["answer"], NEW_ANSWER)
        seeded = payload(call(server, "get_answer", {"ref": self.rid}))
        self.assertEqual(seeded, {"answer": ANSWER, "aliases": [ALIAS]})

    def test_admin_updates_status_and_text_over_http(self) -> None:
        server = self.admin_server()
        self.assertFalse(call(server, "update_riddle", {"ref": self.rid, "changes": {"theme": "dusk"}})["isError"])
        self.assertFalse(call(server, "set_status", {"ref": self.rid, "status": "retired"})["isError"])
        row = self.core.get_riddle(admin(), self.rid)
        self.assertEqual((row["theme"], row["status"]), ("dusk", "retired"))

    def test_bad_token_is_an_error_result_not_an_exception(self) -> None:
        with self.assertRaises(Forbidden):
            fetch_principal(self.base, "rmt_not_a_real_token")
        server = McpServer(RemoteCore(self.base, "rmt_not_a_real_token"), forged(*VIDEO_THREAD_SCOPES), None)
        result = call(server, "next_riddle", {})
        self.assertTrue(result["isError"])
        self.assertEqual(text_of(result), "invalid token")

    def test_next_riddle_with_no_match_gives_a_null_riddle(self) -> None:
        result = call(self.video_server(), "next_riddle", {"language": "tl"})
        self.assertFalse(result["isError"])
        self.assertEqual(payload(result), {"riddle": None})

    def test_server_down_is_a_clean_error(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        server = McpServer(RemoteCore(f"http://127.0.0.1:{port}", self.thread_token), forged(*VIDEO_THREAD_SCOPES))
        result = call(server, "next_riddle", {})
        self.assertTrue(result["isError"])
        self.assertEqual(text_of(result), UNREACHABLE)

    def test_ai_tools_report_not_configured_over_http(self) -> None:
        result = call(self.admin_server(), "suggest_edit", {"ref": self.rid, "action": "tighten"})
        self.assertTrue(result["isError"])
        self.assertEqual(text_of(result), "AI is not configured")


if __name__ == "__main__":
    unittest.main()
