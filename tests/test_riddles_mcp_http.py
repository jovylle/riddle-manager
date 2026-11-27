"""MCP over HTTP at POST /mcp: auth, scope filtering, JSON-RPC replies and the HTTP guards.

Every answer here is a made-up fixture. The server runs on an ephemeral loopback port with an in-memory Core.
"""
import http.client
import json
import os
import tempfile
import threading
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

from riddles import mcp
from riddles.api import make_server
from riddles.core import Core
from riddles.db import connect
from riddles.models import ALL_SCOPES, VIDEO_THREAD_SCOPES, Principal, admin
from riddles.tokens import TokenStore

ANSWER = "zorbulon"
ALIAS = "zorb"
LINE = "I hum in the dark and nobody sees my face."
READ_TOOLS = {"list_riddles", "get_riddle", "next_riddle", "get_cast", "get_prompt_safe_riddle", "find_duplicates",
              "check_text_for_leaks", "list_episodes"}
WRITE_TOOLS = {"create_riddle", "update_riddle", "set_status", "set_cast"}
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601


@dataclass(frozen=True)
class Resp:
    status: int
    headers: dict[str, str]
    body: bytes

    def data(self) -> Any:
        return json.loads(self.body) if self.body else None

    def text(self) -> str:
        return self.body.decode("utf-8")


class HttpMcpCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"RIDDLES_HOME": str(self.root / "home")})
        self.env.start()
        self.core = Core(connect(":memory:"))
        self.tokens = TokenStore(self.root / "tokens.json")
        self.boss = self.tokens.issue_ephemeral("boss", ALL_SCOPES)
        self.video, _ = self.tokens.create("video-thread", VIDEO_THREAD_SCOPES)
        self.reader, _ = self.tokens.create("reader", ("riddles:read",))
        self.nobody, _ = self.tokens.create("nobody", ())
        self.rid = int(self.core.create_riddle(
            admin(), language="en", text=LINE, answer=ANSWER, aliases=[ALIAS], tags=["dark"],
            notes=f"the answer is {ANSWER}", theme=f"{ANSWER} nights", status="approved", strict=False)["id"])
        self.servers: list[tuple[Any, threading.Thread]] = []
        self.port = self.start_server(with_hook=True)

    def tearDown(self) -> None:
        for server, thread in self.servers:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.core.conn.close()
        self.env.stop()
        self.tmp.cleanup()

    def hook(self, body: bytes, who: Principal) -> tuple[int, bytes]:
        return mcp.handle_http(body, who, self.core, None)

    def start_server(self, *, with_hook: bool) -> int:
        server = make_server(self.core, self.tokens, None, None, "127.0.0.1", 0, videos_dir=self.root / "videos",
                             cast_dir=self.root / "cast", mcp_handler=self.hook if with_hook else None)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.servers.append((server, thread))
        return int(server.server_address[1])

    def send(self, method: str, path: str = "/mcp", *, body: Any = None, raw: bytes | None = None,
             token: str | None = None, headers: dict[str, str] | None = None) -> Resp:
        payload = raw if raw is not None else (None if body is None else json.dumps(body).encode("utf-8"))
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

    def rpc(self, method: str, params: Any = None, *, token: str | None) -> Resp:
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            message["params"] = params
        return self.send("POST", body=message, token=token)

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None, *, token: str | None) -> Resp:
        return self.rpc("tools/call", {"name": name, "arguments": arguments or {}}, token=token)

    def tool_names(self, token: str | None) -> set[str]:
        resp = self.rpc("tools/list", token=token)
        return {tool["name"] for tool in resp.data()["result"]["tools"]}


class ProtocolTests(HttpMcpCase):
    def test_initialize_returns_server_info_and_the_tools_capability(self) -> None:
        resp = self.rpc("initialize", {"protocolVersion": mcp.LATEST_VERSION, "capabilities": {},
                                       "clientInfo": {"name": "test-client", "version": "0"}}, token=self.video)
        self.assertEqual(resp.status, 200)
        result = resp.data()["result"]
        self.assertEqual(result["protocolVersion"], mcp.LATEST_VERSION)
        self.assertEqual(result["serverInfo"]["name"], "riddle-manager")
        self.assertIn("tools", result["capabilities"])

    def test_tools_call_returns_the_riddle_json(self) -> None:
        resp = self.call_tool("get_riddle", {"ref": self.rid}, token=self.video)
        self.assertEqual(resp.status, 200)
        result = resp.data()["result"]
        self.assertFalse(result["isError"])
        self.assertIn(LINE, result["content"][0]["text"])

    def test_notification_is_202_with_an_empty_body(self) -> None:
        resp = self.send("POST", body={"jsonrpc": "2.0", "method": "notifications/initialized"}, token=self.video)
        self.assertEqual(resp.status, 202)
        self.assertEqual(resp.body, b"")

    def test_bad_json_is_a_jsonrpc_parse_error(self) -> None:
        resp = self.send("POST", raw=b"{nope", token=self.video)
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.data()["error"]["code"], PARSE_ERROR)

    def test_bytes_that_are_not_utf8_are_a_parse_error(self) -> None:
        resp = self.send("POST", raw=b"\xff\xfe{}", token=self.video)
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.data()["error"]["code"], PARSE_ERROR)

    def test_batch_is_refused(self) -> None:
        batch = [{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "id": 2, "method": "ping"}]
        resp = self.send("POST", body=batch, token=self.video)
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.data()["error"]["code"], INVALID_REQUEST)
        self.assertIn("batches", resp.data()["error"]["message"])

    def test_a_json_scalar_is_an_invalid_request(self) -> None:
        resp = self.send("POST", raw=b"42", token=self.video)
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.data()["error"]["code"], INVALID_REQUEST)

    def test_unknown_method_is_a_jsonrpc_error_in_a_200_reply(self) -> None:
        resp = self.rpc("no/such/method", token=self.video)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.data()["error"]["code"], METHOD_NOT_FOUND)


class ScopeTests(HttpMcpCase):
    def test_the_answers_tool_is_not_listed_without_answers_read(self) -> None:
        names = self.tool_names(self.video)
        self.assertNotIn("get_answer", names)
        self.assertIn("list_riddles", names)
        self.assertIn("record_episode", names)
        self.assertNotIn("create_riddle", names)

    def test_a_read_only_token_sees_only_read_tools(self) -> None:
        names = self.tool_names(self.reader)
        self.assertEqual(names, READ_TOOLS)

    def test_a_token_with_no_scopes_sees_no_tools(self) -> None:
        self.assertEqual(self.tool_names(self.nobody), set())

    def test_the_boss_token_sees_the_answers_tool(self) -> None:
        self.assertIn("get_answer", self.tool_names(self.boss))

    def test_calling_the_answers_tool_without_the_scope_is_an_error(self) -> None:
        resp = self.call_tool("get_answer", {"ref": self.rid}, token=self.video)
        self.assertEqual(resp.status, 200)
        result = resp.data()["result"]
        self.assertTrue(result["isError"])
        self.assertIn("not permitted", result["content"][0]["text"])
        self.assertNotIn(ANSWER, resp.text())

    def test_calling_a_write_tool_without_the_scope_is_an_error(self) -> None:
        resp = self.call_tool("create_riddle", {"language": "en", "text": "A made-up line."}, token=self.reader)
        self.assertTrue(resp.data()["result"]["isError"])
        self.assertIn("not permitted", resp.data()["result"]["content"][0]["text"])
        self.assertTrue(WRITE_TOOLS.isdisjoint(self.tool_names(self.reader)))

    def test_a_token_with_no_scopes_cannot_call_a_read_tool(self) -> None:
        resp = self.call_tool("get_riddle", {"ref": self.rid}, token=self.nobody)
        self.assertTrue(resp.data()["result"]["isError"])
        self.assertNotIn(LINE, resp.text())


class AnswerSafetyTests(HttpMcpCase):
    def test_riddle_tools_never_return_the_answer_to_a_token_without_answers_read(self) -> None:
        cases: list[tuple[str, dict[str, Any]]] = [
            ("get_riddle", {"ref": self.rid}),
            ("list_riddles", {}),
            ("next_riddle", {}),
            ("get_cast", {"ref": self.rid}),
            ("get_prompt_safe_riddle", {"ref": self.rid}),
            ("find_duplicates", {"text": LINE}),
            ("check_text_for_leaks", {"ref": self.rid, "text": LINE}),
            ("list_episodes", {"ref": self.rid}),
        ]
        for name, arguments in cases:
            with self.subTest(tool=name):
                resp = self.call_tool(name, arguments, token=self.video)
                self.assertEqual(resp.status, 200)
                self.assertFalse(resp.data()["result"]["isError"])
                self.assertNotIn(ANSWER, resp.text())
                self.assertNotIn(ALIAS, resp.text())

    def test_the_tool_list_never_contains_the_answer(self) -> None:
        resp = self.rpc("tools/list", token=self.video)
        self.assertNotIn(ANSWER, resp.text())

    def test_the_boss_token_gets_the_answer_through_the_answers_tool(self) -> None:
        resp = self.call_tool("get_answer", {"ref": self.rid}, token=self.boss)
        self.assertIn(ANSWER, resp.data()["result"]["content"][0]["text"])


class HttpGuardTests(HttpMcpCase):
    def test_no_token_is_401(self) -> None:
        resp = self.rpc("tools/list", token=None)
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.data()["error"]["code"], "unauthorized")

    def test_bad_token_is_401_and_the_token_is_never_echoed_or_logged(self) -> None:
        bad = "rm_not-a-real-token"
        with self.assertLogs("riddles.api", level="INFO") as logs:
            resp = self.rpc("tools/list", token=bad)
        self.assertEqual(resp.status, 401)
        self.assertNotIn(bad, resp.text())
        self.assertNotIn(bad, "\n".join(logs.output))

    def test_a_non_bearer_scheme_is_401(self) -> None:
        resp = self.send("POST", body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                         headers={"Authorization": f"Basic {self.video}"})
        self.assertEqual(resp.status, 401)

    def test_get_and_delete_are_405_with_an_allow_header(self) -> None:
        for method in ("GET", "DELETE"):
            with self.subTest(method=method):
                resp = self.send(method, token=self.video)
                self.assertEqual(resp.status, 405)
                self.assertEqual(resp.headers.get("allow"), "POST")

    def test_without_a_hook_the_route_is_404(self) -> None:
        self.port = self.start_server(with_hook=False)
        resp = self.rpc("tools/list", token=self.boss)
        self.assertEqual(resp.status, 404)
        self.assertEqual(resp.data()["error"]["code"], "not_found")

    def test_oversized_body_is_413(self) -> None:
        resp = self.send("POST", raw=b"{}", token=self.video, headers={"Content-Length": str(1024 * 1024 + 1)})
        self.assertEqual(resp.status, 413)
        self.assertEqual(resp.data()["error"]["code"], "payload_too_large")

    def test_wrong_content_type_is_415(self) -> None:
        raw = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")
        resp = self.send("POST", raw=raw, token=self.video, headers={"Content-Type": "text/plain"})
        self.assertEqual(resp.status, 415)
        self.assertEqual(resp.data()["error"]["code"], "unsupported_media_type")

    def test_json_content_type_with_a_charset_is_accepted(self) -> None:
        resp = self.send("POST", body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=self.video,
                         headers={"Content-Type": "application/json; charset=utf-8"})
        self.assertEqual(resp.status, 200)

    def test_a_foreign_origin_is_403(self) -> None:
        resp = self.send("POST", body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=self.video,
                         headers={"Origin": "https://evil.example"})
        self.assertEqual(resp.status, 403)
        self.assertEqual(resp.data()["error"]["code"], "forbidden")

    def test_a_null_origin_is_403(self) -> None:
        resp = self.send("POST", body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=self.video,
                         headers={"Origin": "null"})
        self.assertEqual(resp.status, 403)

    def test_loopback_and_same_origin_are_accepted(self) -> None:
        for origin in (f"http://localhost:{self.port}", f"http://127.0.0.1:{self.port}"):
            with self.subTest(origin=origin):
                resp = self.send("POST", body={"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=self.video,
                                 headers={"Origin": origin})
                self.assertEqual(resp.status, 200)


if __name__ == "__main__":
    unittest.main()
