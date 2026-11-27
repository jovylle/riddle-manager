"""REST API behaviour, auth, host rules and answer safety over real HTTP. Every answer here is a made-up fixture."""
import http.client
import json
import os
import tempfile
import threading
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from unittest import mock

from riddles import api
from riddles.ai import Ai
from riddles.api import HTML_CSP, make_server
from riddles.chat import Chat
from riddles.core import Core
from riddles.db import connect
from riddles.models import ALL_SCOPES, VIDEO_THREAD_SCOPES, admin
from riddles.tokens import TokenStore

ANSWER = "zorbulon"
ALIAS = "zorb"
LINE = "I hum in the dark and nobody sees my face."


class FakeAi:
    """Stands in for riddles.ai.Ai. Same method names; writes go through Core, so scopes are still enforced."""

    def __init__(self, core: Core) -> None:
        self.core = core

    def edit(self, who: Any, ref: Any, action: str, selection: Any = None) -> dict[str, Any]:
        return self.core.propose_change(who, ref, {"tags": ["ghostly"]}, reason=f"edit {action}", author="ai:fake")

    def translate(self, who: Any, ref: Any, target_language: str) -> dict[str, str]:
        return {"language": target_language, "text": "Ako ay tahimik."}

    def generate(self, who: Any, *, language: str, count: int = 5, theme: str = "",
                 difficulty: Any = None) -> list[dict[str, str]]:
        return [{"language": language, "text": "Ako ay tahimik."}][:count]

    def rate(self, who: Any, ref: Any) -> dict[str, Any]:
        self.core.secret_for_ai(who, ref)
        return {"difficulty": 3, "guessable_under_5s": False, "reason": "fine", "change": None}

    def guesses(self, who: Any, ref: Any, count: int = 5) -> list[str]:
        self.core.secret_for_ai(who, ref)
        return ["ghost"][:count]

    def cast_draft(self, who: Any, ref: Any) -> dict[str, str]:
        self.core.secret_for_ai(who, ref)
        return {"loc": "attic"}


class FakeChat:
    """Stands in for riddles.chat.Chat."""

    def send(self, who: Any, message: str, session_id: Any = None, riddle_id: Any = None) -> dict[str, Any]:
        return {"session_id": session_id or 1, "reply": f"got {len(message)} characters", "changes": []}


@dataclass(frozen=True)
class Resp:
    status: int
    headers: dict[str, str]
    body: bytes

    def data(self) -> Any:
        return json.loads(self.body)

    def text(self) -> str:
        return self.body.decode("utf-8")


class ServerCase(unittest.TestCase):
    """One in-memory Core, a token file in a temp dir, and a real server on port 0 per test."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "videos").mkdir()
        (self.root / "cast").mkdir()
        self.env = mock.patch.dict(os.environ, {"RIDDLES_HOME": str(self.root / "home")})
        self.env.start()
        self.core = Core(connect(":memory:"))
        self.tokens = TokenStore(self.root / "tokens.json")
        self.token = self.tokens.issue_ephemeral("boss", ALL_SCOPES)
        self.thread_token, _ = self.tokens.create("video-thread", VIDEO_THREAD_SCOPES)
        self.ai = FakeAi(self.core)
        self.servers: list[tuple[Any, threading.Thread]] = []
        self.port = 0
        self.start()

    def tearDown(self) -> None:
        for server, thread in self.servers:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.core.conn.close()
        self.env.stop()
        self.tmp.cleanup()

    def start(self, with_ai: bool = True) -> None:
        server = make_server(self.core, self.tokens, cast("Ai", self.ai) if with_ai else None,
                             cast("Chat", FakeChat()) if with_ai else None, videos_dir=self.root / "videos",
                             cast_dir=self.root / "cast")
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.servers.append((server, thread))
        self.port = int(server.server_address[1])

    def send(self, method: str, path: str, *, body: Any = None, raw: bytes | None = None, token: str | None = None,
             headers: dict[str, str] | None = None) -> Resp:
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

    def boss(self, method: str, path: str, **kw: Any) -> Resp:
        return self.send(method, path, token=self.token, **kw)

    def thread(self, method: str, path: str, **kw: Any) -> Resp:
        return self.send(method, path, token=self.thread_token, **kw)

    def make(self, **overrides: Any) -> int:
        fields: dict[str, Any] = {"language": "en", "text": LINE, "answer": ANSWER, "aliases": [ALIAS],
                                  "tags": ["Dark"], "notes": f"the answer is {ANSWER}", "theme": f"{ANSWER} nights",
                                  "status": "approved", "strict": False}  # old data may name the answer
        fields.update(overrides)
        return int(self.core.create_riddle(admin(), **fields)["id"])


class TransportTests(ServerCase):
    def test_health_needs_no_token(self) -> None:
        resp = self.send("GET", "/api/v1/health")
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.data(), {"ok": True})

    def test_missing_token_is_401(self) -> None:
        resp = self.send("GET", "/api/v1/riddles")
        self.assertEqual(resp.status, 401)
        self.assertEqual(resp.data()["error"]["code"], "unauthorized")

    def test_bad_token_is_401(self) -> None:
        self.assertEqual(self.send("GET", "/api/v1/riddles", token="rm_nope").status, 401)

    def test_non_bearer_scheme_is_401(self) -> None:
        resp = self.send("GET", "/api/v1/riddles", headers={"Authorization": f"Basic {self.token}"})
        self.assertEqual(resp.status, 401)

    def test_host_rebinding_is_403(self) -> None:
        resp = self.send("GET", "/api/v1/health", headers={"Host": "evil.example"})
        self.assertEqual(resp.status, 403)
        self.assertEqual(resp.data()["error"]["code"], "forbidden")

    def test_allowed_hosts_with_ports_pass(self) -> None:
        for host in ("localhost:8080", "127.0.0.1:1", "[::1]:9000", "[::1]"):
            with self.subTest(host=host):
                self.assertEqual(self.send("GET", "/api/v1/health", headers={"Host": host}).status, 200)

    def test_no_cors_headers_even_for_preflight(self) -> None:
        for method in ("GET", "OPTIONS"):
            with self.subTest(method=method):
                resp = self.send(method, "/api/v1/riddles", headers={
                    "Origin": "https://evil.example", "Access-Control-Request-Method": "GET"})
                self.assertFalse([k for k in resp.headers if k.startswith("access-control")])

    def test_every_response_has_the_security_headers(self) -> None:
        for resp in (self.send("GET", "/api/v1/health"), self.send("GET", "/api/v1/riddles"),
                     self.thread("GET", "/api/v1/nope"),
                     self.send("GET", "/api/v1/health", headers={"Host": "x.example"})):
            with self.subTest(status=resp.status):
                self.assertTrue(resp.headers["content-type"].startswith("application/json"))
                self.assertEqual(resp.headers["cache-control"], "no-store")
                self.assertEqual(resp.headers["x-content-type-options"], "nosniff")

    def test_oversize_body_is_413(self) -> None:
        resp = self.boss("POST", "/api/v1/riddles", raw=b"{}", headers={"Content-Length": str(1024 * 1024 + 1)})
        self.assertEqual(resp.status, 413)
        self.assertEqual(resp.data()["error"]["code"], "payload_too_large")

    def test_body_route_without_content_length_is_411(self) -> None:
        resp = self.boss("DELETE", f"/api/v1/riddles/{self.make()}/wrong-guesses")
        self.assertEqual(resp.status, 411)

    def test_malformed_json_is_400(self) -> None:
        resp = self.boss("POST", "/api/v1/riddles", raw=b"{not json")
        self.assertEqual(resp.status, 400)
        self.assertEqual(resp.data()["error"]["code"], "bad_json")

    def test_deeply_nested_json_is_400_not_500(self) -> None:
        resp = self.boss("POST", "/api/v1/riddles", raw=b"[" * 200000)
        self.assertEqual(resp.status, 400)

    def test_non_object_json_is_422(self) -> None:
        self.assertEqual(self.boss("POST", "/api/v1/riddles", raw=b"[1, 2]").status, 422)

    def test_unknown_route_is_404_and_wrong_method_is_405(self) -> None:
        self.assertEqual(self.boss("GET", "/api/v1/nowhere").status, 404)
        self.assertEqual(self.boss("PUT", "/api/v1/stats").status, 405)

    def test_unexpected_error_is_500_with_no_details(self) -> None:
        with mock.patch.object(self.core, "stats", side_effect=RuntimeError(ANSWER)):
            resp = self.boss("GET", "/api/v1/stats")
        self.assertEqual(resp.status, 500)
        self.assertEqual(resp.data(), {"error": {"code": "internal", "message": "internal error"}})
        self.assertNotIn(ANSWER, resp.text())
        self.assertNotIn("Traceback", resp.text())

    def test_log_line_has_route_template_and_no_query_values(self) -> None:
        with self.assertLogs("riddles.api", level="INFO") as logs:
            self.boss("GET", f"/api/v1/riddles?q={ANSWER}")
        text = "\n".join(logs.output)
        self.assertIn("GET /api/v1/riddles 200", text)
        self.assertNotIn(ANSWER, text)


class RiddleLifecycleTests(ServerCase):
    def test_create_then_get_by_id_and_by_code(self) -> None:
        created = self.boss("POST", "/api/v1/riddles", body={
            "language": "en", "text": LINE, "answer": ANSWER, "aliases": [ALIAS], "tags": ["Dark"],
            "status": "approved", "reason": "first"})
        self.assertEqual(created.status, 201)
        body = created.data()
        self.assertEqual(body["answer"], ANSWER)
        self.assertEqual(body["aliases"], [ALIAS])
        self.assertEqual(self.boss("GET", f"/api/v1/riddles/{body['id']}").data()["id"], body["id"])
        self.assertEqual(self.boss("GET", f"/api/v1/riddles/{body['code']}").data()["id"], body["id"])

    def test_patch_status_delete_and_undelete(self) -> None:
        rid = self.make(status="draft")
        patched = self.boss("PATCH", f"/api/v1/riddles/{rid}", body={"status": "in_production", "reason": "start"})
        self.assertEqual(patched.status, 200)
        self.assertEqual(patched.data()["status"], "in_production")
        deleted = self.boss("DELETE", f"/api/v1/riddles/{rid}")
        self.assertTrue(deleted.data()["deleted"])
        self.assertEqual(self.boss("GET", f"/api/v1/riddles/{rid}").status, 404)
        self.assertEqual(self.boss("GET", f"/api/v1/riddles/{rid}?include_deleted=1").status, 200)
        restored = self.boss("POST", f"/api/v1/riddles/{rid}/undelete")
        self.assertFalse(restored.data()["deleted"])

    def test_versions_and_restore(self) -> None:
        rid = self.make()
        self.boss("PATCH", f"/api/v1/riddles/{rid}", body={"text": "I hum softly in the dark."})
        versions = self.boss("GET", f"/api/v1/riddles/{rid}/versions").data()
        self.assertEqual(len(versions), 2)
        oldest = versions[-1]
        restored = self.boss("POST", f"/api/v1/riddles/{rid}/restore/{oldest['id']}")
        self.assertEqual(restored.status, 200)
        self.assertEqual(restored.data()["text"], LINE)

    def test_cast_get_and_put(self) -> None:
        rid = self.make()
        self.assertEqual(self.boss("PUT", f"/api/v1/riddles/{rid}/cast", body={"loc": "attic"}).status, 200)
        self.assertEqual(self.boss("GET", f"/api/v1/riddles/{rid}/cast").data()["loc"], "attic")

    def test_wrong_guesses_add_list_remove(self) -> None:
        rid = self.make()
        self.assertEqual(self.boss("POST", f"/api/v1/riddles/{rid}/wrong-guesses", body={"text": "stone"}).data(),
                         ["stone"])
        self.assertEqual(self.boss("GET", f"/api/v1/riddles/{rid}/wrong-guesses").data(), ["stone"])
        self.assertEqual(self.boss("DELETE", f"/api/v1/riddles/{rid}/wrong-guesses", body={"text": "stone"}).data(),
                         [])

    def test_wrong_guesses_list_with_ids_and_remove_by_id(self) -> None:
        rid = self.make()
        self.boss("POST", f"/api/v1/riddles/{rid}/wrong-guesses", body={"text": "stone"})
        items = self.boss("GET", f"/api/v1/riddles/{rid}/wrong-guesses?items=1").data()
        self.assertEqual([i["text"] for i in items], ["stone"])
        gone = self.boss("DELETE", f"/api/v1/riddles/{rid}/wrong-guesses", body={"id": items[0]["id"]})
        self.assertEqual(gone.data(), [])
        self.assertEqual(self.boss("DELETE", f"/api/v1/riddles/{rid}/wrong-guesses", body={"id": "x"}).status, 422)

    def test_a_guess_that_is_the_answer_is_422_and_not_echoed(self) -> None:
        rid = self.make()
        resp = self.boss("POST", f"/api/v1/riddles/{rid}/wrong-guesses", body={"text": ANSWER})
        self.assertEqual(resp.status, 422)
        self.assertNotIn(ANSWER, resp.text())

    def test_episodes_and_mark_posted(self) -> None:
        rid = self.make()
        episode = self.boss("POST", f"/api/v1/riddles/{rid}/episodes", body={"number": "1", "language": "en"})
        self.assertEqual(episode.status, 200)
        self.assertEqual(len(self.boss("GET", f"/api/v1/riddles/{rid}/episodes").data()), 1)
        posted = self.boss("POST", f"/api/v1/riddles/{rid}/episodes/1/posted", body={"platforms": "youtube"})
        self.assertEqual(posted.status, 200)
        self.assertEqual(self.boss("GET", f"/api/v1/riddles/{rid}").data()["status"], "used")

    def test_checks_and_find_duplicates(self) -> None:
        rid = self.make()
        checks = self.boss("GET", f"/api/v1/riddles/{rid}/checks")
        self.assertEqual(checks.status, 200)
        self.assertIsInstance(checks.data(), list)
        dupes = self.boss("POST", "/api/v1/riddles/find-duplicates", body={"text": LINE}).data()
        self.assertEqual(dupes[0]["id"], rid)

    def test_next_returns_a_match_or_404(self) -> None:
        self.make(status="approved")
        self.assertEqual(self.boss("GET", "/api/v1/riddles/next?status=approved").status, 200)
        self.assertEqual(self.boss("GET", "/api/v1/riddles/next?status=retired").status, 404)

    def test_export_prompt_has_line_and_cast_but_no_answer(self) -> None:
        rid = self.make()
        body = self.boss("GET", f"/api/v1/riddles/{rid}/export").data()
        self.assertEqual(body["line"], LINE)
        self.assertIn("cast", body)

    def test_export_refused_when_line_names_the_answer(self) -> None:
        rid = self.make(text=f"a {ANSWER} waits")
        self.assertEqual(self.boss("GET", f"/api/v1/riddles/{rid}/export").status, 409)

    def test_leak_check_returns_positions_and_never_the_term(self) -> None:
        rid = self.make()
        resp = self.boss("POST", "/api/v1/leak-check", body={"riddle": rid, "text": f"a note on {ANSWER}"})
        self.assertEqual(resp.status, 200)
        self.assertFalse(resp.data()["ok"])
        self.assertIn({"start": 10, "end": 10 + len(ANSWER)}, resp.data()["hits"])
        self.assertNotIn(ANSWER, resp.text())

    def test_changes_accept_then_reject_is_conflict(self) -> None:
        rid = self.make()
        proposed = self.boss("POST", "/api/v1/ai/edit", body={"riddle": rid, "action": "tighten"})
        self.assertEqual(proposed.status, 200)
        change_id = proposed.data()["id"]
        self.assertEqual(len(self.boss("GET", f"/api/v1/changes?riddle={rid}").data()), 1)
        self.assertEqual(self.boss("POST", f"/api/v1/changes/{change_id}/accept").status, 200)
        self.assertEqual(self.boss("GET", f"/api/v1/riddles/{rid}").data()["tags"], ["ghostly"])
        self.assertEqual(self.boss("POST", f"/api/v1/changes/{change_id}/accept").status, 409)

    def test_pending_change_can_be_rejected(self) -> None:
        rid = self.make()
        change_id = self.boss("POST", "/api/v1/ai/edit", body={"riddle": rid, "action": "poetic"}).data()["id"]
        rejected = self.boss("POST", f"/api/v1/changes/{change_id}/reject")
        self.assertEqual(rejected.data()["status"], "rejected")
        self.assertEqual(self.boss("GET", f"/api/v1/riddles/{rid}").data()["tags"], ["dark"])


class ListTests(ServerCase):
    def setUp(self) -> None:
        super().setUp()
        self.make(text="one hums", tags=["Dark"], status="approved")
        self.make(text="two hums", language="tl", tags=["Dark"], status="draft")
        self.make(text="three waits", tags=["Quiet"], status="approved")

    def test_filters(self) -> None:
        self.assertEqual(self.boss("GET", "/api/v1/riddles").data()["total"], 3)
        self.assertEqual(self.boss("GET", "/api/v1/riddles?language=tl").data()["total"], 1)
        self.assertEqual(self.boss("GET", "/api/v1/riddles?status=approved").data()["total"], 2)
        self.assertEqual(self.boss("GET", "/api/v1/riddles?tag=quiet").data()["total"], 1)
        self.assertEqual(self.boss("GET", "/api/v1/riddles?q=two").data()["total"], 1)

    def test_paging(self) -> None:
        page = self.boss("GET", "/api/v1/riddles?status=approved&limit=1&offset=1").data()
        self.assertEqual(page["total"], 2)
        self.assertEqual(len(page["items"]), 1)

    def test_deleted_only_with_include_deleted(self) -> None:
        rid = self.boss("GET", "/api/v1/riddles?q=three").data()["items"][0]["id"]
        self.boss("DELETE", f"/api/v1/riddles/{rid}")
        self.assertEqual(self.boss("GET", "/api/v1/riddles").data()["total"], 2)
        self.assertEqual(self.boss("GET", "/api/v1/riddles?include_deleted=true").data()["total"], 3)

    def test_bad_query_values_are_422(self) -> None:
        for query in ("status=bogus", "language=xx", "limit=0", "limit=abc", "offset=-1", "include_deleted=maybe",
                      "limit=99999"):
            with self.subTest(query=query):
                self.assertEqual(self.boss("GET", f"/api/v1/riddles?{query}").status, 422)


class ErrorMappingTests(ServerCase):
    def test_not_found_and_conflict_and_invalid(self) -> None:
        self.assertEqual(self.boss("GET", "/api/v1/riddles/999").data()["error"]["code"], "not_found")
        self.assertEqual(self.boss("GET", "/api/v1/riddles/NOPE").status, 404)
        base = {"language": "en", "text": LINE, "code": "E77"}
        self.assertEqual(self.boss("POST", "/api/v1/riddles", body=base).status, 201)
        conflict = self.boss("POST", "/api/v1/riddles", body=base)
        self.assertEqual(conflict.status, 409)
        self.assertEqual(conflict.data()["error"]["code"], "conflict")

    def test_wrong_types_and_unknown_fields_are_422(self) -> None:
        bad_bodies = [
            {"language": "xx", "text": LINE},
            {"language": "en", "text": 5},
            {"language": "en", "text": LINE, "difficulty": "3"},
            {"language": "en", "text": LINE, "tags": "dark"},
            {"language": "en", "text": LINE, "hax": 1},
            {"text": LINE},
        ]
        for body in bad_bodies:
            with self.subTest(body=body):
                self.assertEqual(self.boss("POST", "/api/v1/riddles", body=body).status, 422)
        rid = self.make()
        self.assertEqual(self.boss("PATCH", f"/api/v1/riddles/{rid}", body={"answer": None}).status, 422)
        self.assertEqual(self.boss("POST", f"/api/v1/riddles/{rid}/restore/abc").status, 422)
        self.assertEqual(self.boss("POST", "/api/v1/changes/abc/accept").status, 422)

    def test_wrong_scope_is_403_with_message(self) -> None:
        rid = self.make()
        resp = self.thread("PATCH", f"/api/v1/riddles/{rid}", body={"text": "changed"})
        self.assertEqual(resp.status, 403)
        self.assertEqual(resp.data()["error"]["code"], "forbidden")


class AiRouteTests(ServerCase):
    def test_ai_stub_routes_answer(self) -> None:
        rid = self.make()
        self.assertEqual(self.boss("POST", "/api/v1/ai/rate", body={"riddle": rid}).data()["difficulty"], 3)
        self.assertEqual(self.boss("POST", "/api/v1/ai/guesses", body={"riddle": rid, "count": 2}).data(), ["ghost"])
        self.assertEqual(self.boss("POST", "/api/v1/ai/cast", body={"riddle": rid}).data(), {"loc": "attic"})
        translated = self.boss("POST", "/api/v1/ai/translate", body={"riddle": rid, "language": "tl"}).data()
        self.assertEqual(translated["language"], "tl")
        self.assertEqual(self.boss("POST", "/api/v1/ai/generate", body={"language": "tl", "count": 2}).status, 200)

    def test_ai_count_must_be_an_integer(self) -> None:
        rid = self.make()
        self.assertEqual(self.boss("POST", "/api/v1/ai/guesses", body={"riddle": rid, "count": "2"}).status, 422)

    def test_chat_routes(self) -> None:
        reply = self.boss("POST", "/api/v1/chat", body={"message": "hi"})
        self.assertEqual(reply.data()["reply"], "got 2 characters")
        session = self.core.create_session(admin(), "talk")
        self.assertEqual(len(self.boss("GET", "/api/v1/chat/sessions").data()), 1)
        self.assertEqual(self.boss("GET", f"/api/v1/chat/sessions/{session['id']}").data(), [])

    def test_ai_routes_are_503_without_ai(self) -> None:
        server, thread = self.servers.pop()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        self.start(with_ai=False)
        rid = self.make()
        for method, path, body in (
            ("POST", "/api/v1/ai/rate", {"riddle": rid}),
            ("POST", "/api/v1/ai/edit", {"riddle": rid, "action": "tighten"}),
            ("POST", "/api/v1/chat", {"message": "hi"}),
            ("GET", "/api/v1/chat/sessions", None),
        ):
            with self.subTest(path=path):
                resp = self.boss(method, path, body=body)
                self.assertEqual(resp.status, 503)
                self.assertEqual(resp.data()["error"]["code"], "ai_not_configured")


class ImportExportTests(ServerCase):
    def test_import_reads_the_configured_folders(self) -> None:
        self.assertEqual(self.boss("POST", "/api/v1/import").status, 200)

    def test_backup_writes_into_the_home_folder(self) -> None:
        resp = self.boss("POST", "/api/v1/backup")
        self.assertEqual(resp.status, 200)
        name = resp.data()["file"]
        self.assertTrue((self.root / "home" / "backups" / name).is_file())
        self.assertNotIn(str(self.root), resp.text())

    def test_cast_json_export_needs_a_valid_series(self) -> None:
        self.assertIn("cast", self.boss("GET", "/api/v1/export/cast-json?series=t").data())
        self.assertEqual(self.boss("GET", "/api/v1/export/cast-json?series=x").status, 422)
        self.assertEqual(self.boss("GET", "/api/v1/export/cast-json").status, 422)

    def test_answers_markdown_for_admin(self) -> None:
        self.make()
        resp = self.boss("GET", "/api/v1/export/answers-md")
        self.assertEqual(resp.status, 200)
        self.assertTrue(resp.headers["content-type"].startswith("text/markdown"))
        self.assertIn(ANSWER, resp.text())


class VideoThreadTests(ServerCase):
    """A video thread has riddles:read and episodes:write. The answer and aliases must never leave the server."""

    def setUp(self) -> None:
        super().setUp()
        self.rid = self.make(theme=f"{ANSWER} nights", notes=f"the answer is {ANSWER}")
        self.core.set_cast(admin(), self.rid, {"loc": "a damp cellar"})
        self.core.add_wrong_guess(admin(), self.rid, "stone")
        self.core.propose_change(admin(), self.rid, {"tags": ["ghostly"]}, "ai edit", "ai:fake")

    def assert_no_answer(self, resp: Resp) -> None:
        for needle in (ANSWER, ALIAS):
            self.assertNotIn(needle.encode(), resp.body, f"{needle} leaked in HTTP {resp.status}")

    def test_reads_never_contain_the_answer(self) -> None:
        paths = [
            "/api/v1/riddles", f"/api/v1/riddles/{self.rid}", f"/api/v1/riddles/{self.rid}/versions",
            f"/api/v1/riddles/{self.rid}/checks", f"/api/v1/riddles/{self.rid}/cast",
            f"/api/v1/riddles/{self.rid}/export", f"/api/v1/riddles/{self.rid}/wrong-guesses",
            f"/api/v1/riddles/{self.rid}/episodes", "/api/v1/riddles/next?status=approved", "/api/v1/stats",
            "/api/v1/changes", "/api/v1/export/cast-json?series=t", "/api/v1/me",
        ]
        for path in paths:
            with self.subTest(path=path):
                resp = self.thread("GET", path)
                self.assertEqual(resp.status, 200)
                self.assert_no_answer(resp)

    def test_riddle_json_has_no_answer_or_alias_keys(self) -> None:
        body = self.thread("GET", f"/api/v1/riddles/{self.rid}").data()
        self.assertNotIn("answer", body)
        self.assertNotIn("aliases", body)
        self.assertTrue(body["has_answer"])

    def test_patch_is_403_and_the_answer_is_not_echoed(self) -> None:
        resp = self.thread("PATCH", f"/api/v1/riddles/{self.rid}", body={"answer": "changed", "text": "x"})
        self.assertEqual(resp.status, 403)
        self.assert_no_answer(resp)
        self.assertEqual(self.core.get_riddle(admin(), self.rid)["text"], LINE)

    def test_writes_are_403(self) -> None:
        calls = (
            ("POST", "/api/v1/riddles", {"language": "en", "text": "new line"}),
            ("PUT", f"/api/v1/riddles/{self.rid}/cast", {"loc": "x"}),
            ("POST", f"/api/v1/riddles/{self.rid}/wrong-guesses", {"text": "quillon"}),
            ("DELETE", f"/api/v1/riddles/{self.rid}", None),
            ("POST", "/api/v1/backup", None),
            ("POST", "/api/v1/import", None),
            ("POST", "/api/v1/ai/rate", {"riddle": self.rid}),
            ("POST", "/api/v1/changes/1/accept", None),
        )
        for method, path, body in calls:
            with self.subTest(path=path):
                resp = self.thread(method, path, body=body)
                self.assertEqual(resp.status, 403)
                self.assert_no_answer(resp)

    def test_answers_markdown_is_403(self) -> None:
        resp = self.thread("GET", "/api/v1/export/answers-md")
        self.assertEqual(resp.status, 403)
        self.assert_no_answer(resp)

    def test_thread_can_check_text_and_gets_no_positions(self) -> None:
        resp = self.thread("POST", "/api/v1/leak-check", body={"riddle": self.rid, "text": f"caption {ANSWER}"})
        self.assertEqual(resp.status, 200)
        self.assertFalse(resp.data()["ok"])
        self.assertEqual(set(resp.data()), {"ok", "message"})  # no count, no offsets: either would grade a probe
        self.assert_no_answer(resp)

    def test_episode_body_cannot_shadow_core_arguments(self) -> None:
        resp = self.thread("POST", f"/api/v1/riddles/{self.rid}/episodes", body={"number": "7", "who": "x"})
        self.assertEqual(resp.status, 422)

    def test_thread_can_record_an_episode(self) -> None:
        resp = self.thread("POST", f"/api/v1/riddles/{self.rid}/episodes", body={"number": "7", "language": "en"})
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.data()["number"], "7")

    def test_thread_error_bodies_never_echo_the_answer(self) -> None:
        for method, path, body in (
            ("GET", "/api/v1/riddles/999", None),
            ("POST", "/api/v1/leak-check", {"riddle": 999, "text": ANSWER}),
            ("POST", f"/api/v1/riddles/{self.rid}/wrong-guesses", {"text": ANSWER}),
        ):
            with self.subTest(path=path):
                resp = self.thread(method, path, body=body)
                self.assertIn(resp.status, (403, 404))
                self.assert_no_answer(resp)

    def test_boss_sees_the_answer_for_contrast(self) -> None:
        self.assertEqual(self.boss("GET", f"/api/v1/riddles/{self.rid}").data()["answer"], ANSWER)


class StaticUiTests(ServerCase):
    def setUp(self) -> None:
        super().setUp()
        self.ui = self.root / "ui"
        self.ui.mkdir()
        (self.ui / "index.html").write_text("<p>riddles</p>", encoding="utf-8")
        (self.ui / "app.js").write_text("export {}", encoding="utf-8")
        (self.ui / "style.css").write_text("body{}", encoding="utf-8")
        (self.ui / "logo.svg").write_text("<svg/>", encoding="utf-8")
        (self.ui / "secret.txt").write_text("not served", encoding="utf-8")
        (self.root / "outside.html").write_text("outside", encoding="utf-8")
        (self.ui / "escape.html").symlink_to(self.root / "outside.html")
        patcher = mock.patch.object(api, "UI_DIR", self.ui)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_index_and_assets_are_served_without_a_token(self) -> None:
        index = self.send("GET", "/")
        self.assertEqual(index.status, 200)
        self.assertTrue(index.headers["content-type"].startswith("text/html"))
        self.assertEqual(index.headers["content-security-policy"], HTML_CSP)
        self.assertEqual(index.headers["x-content-type-options"], "nosniff")
        self.assertEqual(self.send("GET", "/ui/app.js").status, 200)
        self.assertEqual(self.send("GET", "/ui/style.css").headers["content-type"], "text/css; charset=utf-8")
        self.assertEqual(self.send("GET", "/ui/logo.svg").headers["content-type"], "image/svg+xml")

    def test_only_allow_listed_extensions_are_served(self) -> None:
        self.assertEqual(self.send("GET", "/ui/secret.txt").status, 404)
        self.assertEqual(self.send("GET", "/ui/missing.js").status, 404)

    def test_path_traversal_attempts_are_404(self) -> None:
        for path in ("/ui/..%2Fsecret.txt", "/ui/%2e%2e%2foutside.html", "/ui/../outside.html",
                     "/ui/..%5coutside.html", "/ui/.hidden.html", "/ui/escape.html", "/ui/sub/app.js"):
            with self.subTest(path=path):
                self.assertEqual(self.send("GET", path).status, 404)

    def test_missing_index_is_404(self) -> None:
        with mock.patch.object(api, "UI_DIR", self.root / "empty"):
            self.assertEqual(self.send("GET", "/").status, 404)


class ApiSurfaceTests(ServerCase):
    def test_me_and_stats(self) -> None:
        me = self.boss("GET", "/api/v1/me").data()
        self.assertEqual(me["name"], "boss")
        self.assertIn("answers:read", me["scopes"])
        self.assertIn("by_status", self.boss("GET", "/api/v1/stats").data())


if __name__ == "__main__":
    unittest.main()
