"""MCP server behaviour and answer safety. Every answer here is a made-up fixture, never a real riddle answer."""
import io
import json
import unittest
from typing import Any

from riddles import models
from riddles.core import Core, Row
from riddles.db import connect
from riddles.mcp import LATEST_VERSION, McpServer, run
from riddles.models import Principal, admin, with_scopes

ANSWER = "zorbulon"
LINE = "I hum in the dark and nobody sees my face."
READ_TOOLS = {"list_riddles", "get_riddle", "next_riddle", "get_cast", "get_prompt_safe_riddle", "find_duplicates",
              "check_text_for_leaks", "list_episodes"}
EPISODE_TOOLS = {"record_episode", "mark_posted"}
ADMIN_ONLY = {"get_answer", "create_riddle", "update_riddle", "set_status", "set_cast", "suggest_edit",
              "generate_riddles"}


class StubAi:
    """Matches the AiLike protocol. Records calls and returns made-up results."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def edit(self, who: Principal, ref: int | str, action: str, selection: str | None = None) -> Row:
        self.calls.append(f"edit:{action}:{who.name}")
        return {"id": 1, "action": action, "status": "pending"}

    def generate(self, who: Principal, *, language: str, count: int = 5, theme: str = "",
                 difficulty: int | None = None) -> list[Row]:
        self.calls.append(f"generate:{language}:{count}")
        return [{"code": "E90", "language": language, "source": "ai"}]


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.core = Core(connect(":memory:"))
        self.boss = admin()
        self.video = with_scopes("video-thread", models.VIDEO_THREAD_SCOPES)
        self.rid = int(self.core.create_riddle(
            self.boss, language="en", text=LINE, answer=ANSWER, aliases=["zorb"], tags=["dark"],
            notes=f"the answer is {ANSWER}", theme=f"{ANSWER} nights", status="approved",
            strict=False)["id"])

    def tearDown(self) -> None:
        self.core.conn.close()

    def server(self, principal: Principal | None = None, ai: StubAi | None = None) -> McpServer:
        return McpServer(self.core, principal or self.video, ai)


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


def tool_names(server: McpServer) -> set[str]:
    reply = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert reply is not None
    return {t["name"] for t in reply["result"]["tools"]}


def replies(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines()]


class ProtocolTests(Fixture):
    def test_initialize_echoes_known_version_and_reports_tools(self) -> None:
        reply = self.server().handle({"jsonrpc": "2.0", "id": 7, "method": "initialize",
                                      "params": {"protocolVersion": "2024-11-05"}})
        assert reply is not None
        self.assertEqual(reply["id"], 7)
        result = reply["result"]
        self.assertEqual(result["protocolVersion"], "2024-11-05")
        self.assertEqual(result["capabilities"], {"tools": {}})
        self.assertEqual(result["serverInfo"], {"name": "riddle-manager", "version": "0.1.0"})

    def test_unknown_client_version_gets_latest(self) -> None:
        reply = self.server().handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                      "params": {"protocolVersion": "1999-01-01"}})
        assert reply is not None
        self.assertEqual(reply["result"]["protocolVersion"], LATEST_VERSION)

    def test_ping_returns_empty_result(self) -> None:
        reply = self.server().handle({"jsonrpc": "2.0", "id": "p", "method": "ping"})
        self.assertEqual(reply, {"jsonrpc": "2.0", "id": "p", "result": {}})

    def test_notifications_get_no_reply(self) -> None:
        self.assertIsNone(self.server().handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(self.server().handle({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                                "params": {"requestId": 3}}))

    def test_unknown_method_is_method_not_found(self) -> None:
        reply = self.server().handle({"jsonrpc": "2.0", "id": 5, "method": "resources/list"})
        assert reply is not None
        self.assertEqual(reply["error"]["code"], -32601)
        self.assertEqual(reply["id"], 5)

    def test_bad_params_is_invalid_params(self) -> None:
        for params in ("nope", {"name": 3}, {"name": "get_riddle", "arguments": [1]}, {}):
            reply = self.server().handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": params})
            assert reply is not None
            self.assertEqual(reply["error"]["code"], -32602, params)

    def test_message_without_method_is_invalid_request(self) -> None:
        reply = self.server().handle({"jsonrpc": "2.0", "id": 4})
        assert reply is not None
        self.assertEqual(reply["error"]["code"], -32600)

    def test_malformed_json_line_is_parse_error_with_null_id(self) -> None:
        reply = self.server().process_line("{not json")
        self.assertEqual(reply, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})

    def test_non_object_json_is_invalid_request(self) -> None:
        reply = self.server().process_line("[1, 2]")
        assert reply is not None
        self.assertEqual(reply["error"]["code"], -32600)


class ToolListTests(Fixture):
    def test_every_tool_has_a_schema_and_says_the_answer_is_private(self) -> None:
        reply = self.server(admin()).handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert reply is not None
        tools = reply["result"]["tools"]
        self.assertTrue(tools)
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object", tool["name"])
            self.assertIs(tool["inputSchema"]["additionalProperties"], False, tool["name"])
            self.assertIn("private", tool["description"], tool["name"])
            self.assertTrue(tool["description"], tool["name"])

    def test_admin_sees_every_tool(self) -> None:
        self.assertEqual(tool_names(self.server(admin())), READ_TOOLS | EPISODE_TOOLS | ADMIN_ONLY)

    def test_video_thread_sees_only_read_and_episode_tools(self) -> None:
        names = tool_names(self.server())
        self.assertEqual(names, READ_TOOLS | EPISODE_TOOLS)
        for hidden in ("create_riddle", "get_answer", "suggest_edit"):
            self.assertNotIn(hidden, names)

    def test_hidden_tool_call_is_not_permitted(self) -> None:
        result = call(self.server(), "get_answer", {"ref": self.rid})
        self.assertTrue(result["isError"])
        self.assertIn("not permitted", text_of(result))

    def test_unknown_tool_looks_the_same_as_a_hidden_one(self) -> None:
        result = call(self.server(admin()), "no_such_tool")
        self.assertTrue(result["isError"])
        self.assertIn("not permitted", text_of(result))


class AnswerSafetyTests(Fixture):
    def test_video_thread_never_sees_the_answer_in_any_response(self) -> None:
        server = self.server()
        calls: list[tuple[str, dict[str, Any]]] = [
            ("list_riddles", {"language": "en"}),
            ("get_riddle", {"ref": self.rid}),
            ("get_riddle", {"ref": "E01"}),
            ("get_riddle", {"ref": 999}),
            ("next_riddle", {"language": "en"}),
            ("get_prompt_safe_riddle", {"ref": self.rid}),
            ("check_text_for_leaks", {"ref": self.rid, "text": "a clean caption"}),
            ("check_text_for_leaks", {"ref": self.rid, "text": f"a caption with {ANSWER}"}),
            ("get_cast", {"ref": self.rid}),
            ("find_duplicates", {"text": LINE}),
            ("list_episodes", {"ref": self.rid}),
            ("get_answer", {"ref": self.rid}),
            ("create_riddle", {"language": "en", "text": "x", "answer": ANSWER}),
            ("set_cast", {"ref": self.rid, "cast": {"loc": ANSWER}}),
            ("record_episode", {"ref": self.rid, "number": "1", "fields": {"project_slug": "ep-one"}}),
        ]
        texts = [text_of(call(server, name, args)) for name, args in calls]
        texts.append(json.dumps(server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})))
        texts.append(json.dumps(server.process_line("{broken")))
        texts.append(json.dumps(server.handle({"jsonrpc": "2.0", "id": 2, "method": "nope"})))
        for text in texts:
            self.assertNotIn(ANSWER, text)

    def test_video_thread_reads_are_redacted(self) -> None:
        got = payload(call(self.server(), "get_riddle", {"ref": self.rid}))
        self.assertNotIn("answer", got)
        self.assertNotIn("aliases", got)
        self.assertEqual(got["notes"], "the answer is [hidden]")
        self.assertEqual(got["theme"], "[hidden] nights")

    def test_admin_can_get_the_answer(self) -> None:
        got = payload(call(self.server(admin()), "get_answer", {"ref": self.rid}))
        self.assertEqual(got, {"answer": ANSWER, "aliases": ["zorb"]})

    def test_check_text_returns_a_count_and_no_positions_for_a_thread(self) -> None:
        got = payload(call(self.server(), "check_text_for_leaks", {"ref": self.rid, "text": f"x {ANSWER}"}))
        self.assertFalse(got["ok"])
        self.assertGreaterEqual(got["hit_count"], 1)
        self.assertNotIn("hits", got)
        self.assertNotIn(ANSWER, json.dumps(got))

    def test_clean_text_passes_the_check(self) -> None:
        got = payload(call(self.server(), "check_text_for_leaks", {"ref": self.rid, "text": "a clean caption"}))
        self.assertTrue(got["ok"])
        self.assertEqual(got["hit_count"], 0)


class FlowTests(Fixture):
    def test_next_then_record_episode_then_mark_posted(self) -> None:
        server = self.server()
        nxt = payload(call(server, "next_riddle", {"language": "en"}))["riddle"]
        self.assertEqual(nxt["id"], self.rid)
        episode = payload(call(server, "record_episode",
                               {"ref": nxt["code"], "number": "1", "fields": {"project_slug": "ep-one"}}))
        self.assertEqual(episode["project_slug"], "ep-one")
        payload(call(server, "mark_posted", {"ref": self.rid, "number": "1", "platforms": "tiktok"}))
        listed = payload(call(server, "list_episodes", {"ref": self.rid}))
        self.assertEqual(listed[0]["platforms"], "tiktok")
        self.assertEqual(payload(call(server, "get_riddle", {"ref": self.rid}))["status"], "used")
        self.assertEqual(payload(call(server, "next_riddle", {"language": "en"})), {"riddle": None})

    def test_admin_creates_and_updates_and_sets_status(self) -> None:
        server = self.server(admin())
        made = payload(call(server, "create_riddle", {"language": "en", "text": "A new line here.",
                                                      "code": "E50", "answer": "newword", "tags": ["quillon"]}))
        self.assertEqual(made["code"], "E50")
        updated = payload(call(server, "update_riddle", {"ref": "E50", "changes": {"text": "Another line."},
                                                         "reason": "tighten"}))
        self.assertEqual(updated["text"], "Another line.")
        self.assertEqual(payload(call(server, "set_status", {"ref": "E50", "status": "approved"}))["status"],
                         "approved")
        self.assertEqual(payload(call(server, "get_answer", {"ref": "E50"}))["answer"], "newword")

    def test_video_thread_cannot_change_riddles(self) -> None:
        result = call(self.server(), "update_riddle", {"ref": self.rid, "changes": {"text": "x y z"}})
        self.assertTrue(result["isError"])
        self.assertIn("not permitted", text_of(result))


class AiToolTests(Fixture):
    def test_ai_tools_use_the_stub(self) -> None:
        stub = StubAi()
        server = self.server(admin(), stub)
        edit = payload(call(server, "suggest_edit", {"ref": self.rid, "action": "tighten", "selection": "dark"}))
        self.assertEqual(edit["status"], "pending")
        drafts = payload(call(server, "generate_riddles", {"language": "en", "count": 2, "theme": "quillon"}))
        self.assertEqual(drafts[0]["source"], "ai")
        self.assertEqual(stub.calls, ["edit:tighten:admin", "generate:en:2"])

    def test_ai_tools_without_ai_say_not_configured(self) -> None:
        server = self.server(admin(), None)
        for name, args in (("suggest_edit", {"ref": self.rid, "action": "poetic"}),
                           ("generate_riddles", {"language": "en", "count": 1})):
            result = call(server, name, args)
            self.assertTrue(result["isError"])
            self.assertEqual(text_of(result), "AI is not configured")

    def test_ai_tools_are_hidden_from_video_thread(self) -> None:
        stub = StubAi()
        result = call(self.server(ai=stub), "suggest_edit", {"ref": self.rid, "action": "poetic"})
        self.assertTrue(result["isError"])
        self.assertEqual(stub.calls, [])


class ArgumentTests(Fixture):
    def test_wrong_argument_types_are_tool_errors_not_exceptions(self) -> None:
        server = self.server(admin(), StubAi())
        bad: list[tuple[str, dict[str, Any]]] = [
            ("get_riddle", {"ref": 1.5}),
            ("get_riddle", {"ref": True}),
            ("get_riddle", {}),
            ("list_riddles", {"limit": "10"}),
            ("list_riddles", {"language": "fr"}),
            ("list_riddles", {"unknown": 1}),
            ("create_riddle", {"language": 5, "text": "x"}),
            ("create_riddle", {"language": "en", "text": "x", "difficulty": 9}),
            ("create_riddle", {"language": "en", "text": "x", "tags": "dark"}),
            ("update_riddle", {"ref": self.rid, "changes": {"created_at": "x"}}),
            ("record_episode", {"ref": self.rid, "number": 1}),
            ("suggest_edit", {"ref": self.rid, "action": "explode"}),
            ("generate_riddles", {"language": "en", "count": 0}),
            ("set_cast", {"ref": self.rid, "cast": {"nope": "x"}}),
        ]
        for name, args in bad:
            result = call(server, name, args)
            self.assertTrue(result["isError"], (name, args))
            self.assertNotIn("Traceback", text_of(result))

    def test_domain_errors_keep_only_the_message(self) -> None:
        result = call(self.server(admin()), "get_riddle", {"ref": "Z99"})
        self.assertTrue(result["isError"])
        self.assertEqual(text_of(result), "riddle Z99 not found")

    def test_unexpected_failure_is_a_generic_tool_error(self) -> None:
        class Broken(Core):
            def get_riddle(self, who: Principal, ref: Any, include_deleted: bool = False) -> Row:
                raise RuntimeError("secret detail")

        server = McpServer(Broken(self.core.conn), admin())
        result = call(server, "get_riddle", {"ref": self.rid})
        self.assertTrue(result["isError"])
        self.assertEqual(text_of(result), "internal error")


class StdioTests(Fixture):
    def test_run_answers_each_request_in_order_and_writes_one_line_each(self) -> None:
        request_lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            "{broken json",
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "get_riddle", "arguments": {"ref": self.rid}}}),
            "",
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "unknown/thing"}),
        ]
        out = io.StringIO()
        run(self.core, self.video, None, stdin=io.StringIO("\n".join(request_lines) + "\n"), stdout=out)
        got = replies(out.getvalue())
        self.assertEqual([r.get("id") for r in got], [1, 2, None, 3, 4])
        self.assertEqual(got[0]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(got[1], {"jsonrpc": "2.0", "id": 2, "result": {}})
        self.assertEqual(got[2]["error"]["code"], -32700)
        self.assertFalse(got[3]["result"]["isError"])
        self.assertEqual(got[4]["error"]["code"], -32601)
        self.assertNotIn(ANSWER, out.getvalue())

    def test_run_with_ai_none_still_serves_tools(self) -> None:
        out = io.StringIO()
        run(self.core, admin(), None, stdin=io.StringIO(json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "get_answer", "arguments": {"ref": self.rid}}}) + "\n"), stdout=out)
        got = replies(out.getvalue())
        self.assertEqual(len(got), 1)
        self.assertEqual(payload(got[0]["result"]), {"answer": ANSWER, "aliases": ["zorb"]})


if __name__ == "__main__":
    unittest.main()
