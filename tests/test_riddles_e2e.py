"""End to end: real processes (CLI, `serve`, `mcp`) with a fake model command and made-up riddles.

Nothing here touches ~/riddle-videos or the video repo. Every riddle and answer is a fixture.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
ANSWER = "zorbulon"
PASSPHRASE = "fixture passphrase for the tests only"
OTHER = "wrenlight"
FAKE_MODEL = textwrap.dedent('''
    import json, sys
    p = sys.stdin.read()
    if "Rate this riddle" in p:
        out = {"difficulty": 4, "guessable_under_5s": False, "reason": "needs a leap"}
    elif "Rewrite the text below" in p:
        out = {"text": "I hum where no one looks.", "reason": "shorter"}
    elif "Write " in p and "new riddles" in p:
        out = {"riddles": [{"text": "Stairs that breathe when the house sleeps.", "answer": "kestrelowsows",
                            "aliases": [], "tags": ["house"], "difficulty": 3}]}
    elif "plausible but WRONG" in p:
        out = {"guesses": ["a clock", "a curtain"]}
    elif "Draft the cast" in p:
        out = {"loc": "an empty hall", "pal": "grey and teal"}
    elif "Adapt this riddle" in p:
        out = {"text": "Humuhuni ako sa dilim."}
    else:
        out = {"reply": "Hello from the fake model."}
    print(json.dumps(out))
''')


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Response:
    def __init__(self, status: int, raw: str) -> None:
        self.status, self.raw = status, raw

    def data(self) -> Any:
        return json.loads(self.raw)


class E2ETests(unittest.TestCase):
    server: subprocess.Popen[str] | None = None

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        (self.root / "model.py").write_text(FAKE_MODEL, encoding="utf-8")
        self.env = {**os.environ, "RIDDLES_HOME": str(self.home), "PYTHONPATH": str(REPO),
                    "RIDDLES_AI_CMD": f"{sys.executable} {self.root / 'model.py'}"}
        self.env.pop("RIDDLES_TOKEN", None)
        self.leaks: list[str] = []  # every raw output that a thread-level caller received

    def tearDown(self) -> None:
        if self.server is not None:
            self.server.terminate()
            self.server.wait(timeout=10)
            if self.server.stdout:
                self.server.stdout.close()

    # ---- helpers --------------------------------------------------------------------------

    def cli(self, *args: str, stdin: str = "", env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-m", "riddles", *args], input=stdin, capture_output=True, text=True,
                              env=env or self.env, cwd=REPO, timeout=60, check=False)

    def write_sources(self) -> tuple[Path, Path]:
        videos, cast = self.root / "videos", self.root / "cast"
        (videos / "episodes" / "1").mkdir(parents=True)
        cast.mkdir()
        (videos / "answers.md").write_text(
            "# Answers (fixture)\n\n| Episode | Riddle | Answer |\n|---|---|---|\n"
            f"| 1 | I hum in the dark and nobody sees my face. | {ANSWER} |\n"
            f"| 2 | Pale things drift past a window at dusk. | {OTHER} |\n", encoding="utf-8")
        (videos / "episodes" / "1" / "episode.json").write_text(json.dumps({"flow_user": 3, "noun": ANSWER}))
        (cast / "cast-t-series.json").write_text(json.dumps({"style": "s", "cast": {}}))
        (cast / "cast-e-series.json").write_text(json.dumps({"style": "s", "cast": {}}))
        return videos, cast

    def start_server(self) -> tuple[str, str]:
        port = free_port()
        self.server = subprocess.Popen([sys.executable, "-m", "riddles", "serve", "--port", str(port)],
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=self.env,
                                       cwd=REPO)
        assert self.server.stdout is not None
        line = self.server.stdout.readline().strip()
        self.assertIn("#token=", line)
        return f"http://127.0.0.1:{port}", line.split("#token=", 1)[1]

    @staticmethod
    def call(base: str, token: str | None, method: str, path: str, body: Any = None) -> Response:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return Response(resp.status, resp.read().decode())
        except urllib.error.HTTPError as err:
            with err:
                return Response(err.code, err.read().decode())

    def thread_token(self) -> str:
        return self.thread_token_with(self.env)

    def thread_token_with(self, env: dict[str, str]) -> str:
        out = self.cli("token", "create", "--name", "video-thread", "--video-thread", env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.strip()

    # ---- scenarios ------------------------------------------------------------------------

    def test_import_verify_and_export_round_trip(self) -> None:
        videos, cast = self.write_sources()
        dry = self.cli("import", "--dry-run", "--videos-dir", str(videos), "--cast-dir", str(cast))
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertFalse((self.home / "riddles.db").exists())
        real = self.cli("import", "--videos-dir", str(videos), "--cast-dir", str(cast))
        self.assertEqual(real.returncode, 0, real.stderr)
        self.assertNotIn(ANSWER, real.stdout + real.stderr)
        ok = self.cli("verify", "--answers-md", str(videos / "answers.md"))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertNotIn(ANSWER, ok.stdout)
        out = self.root / "export.md"
        self.assertEqual(self.cli("export-answers-md", "--out", str(out)).returncode, 0)
        self.assertEqual(out.read_text(), (videos / "answers.md").read_text())
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.cli("import", "--videos-dir", str(videos), "--cast-dir", str(cast)).returncode, 0)
        listed = self.cli("list")
        self.assertIn("2", listed.stdout)
        self.assertEqual(listed.stdout.count("\n"), 3)  # total line plus two riddles

    def test_cli_show_hides_the_answer_without_a_terminal(self) -> None:
        self.cli("add", "--language", "en", "--text", "I hum in the dark.", "--answer", ANSWER, "--code", "X1")
        shown = self.cli("show", "X1", "--reveal")
        self.assertNotIn(ANSWER, shown.stdout)
        self.assertNotEqual(self.cli("show", "X1").returncode, 1)
        self.assertNotIn(ANSWER, self.cli("show", "X1").stdout)

    def test_rest_ui_flow_with_ai_and_a_video_thread(self) -> None:
        base, admin_token = self.start_server()
        thread = self.thread_token()
        created = self.call(base, admin_token, "POST", "/api/v1/riddles", {
            "language": "en", "text": "I hum in the dark and nobody sees my face.", "answer": ANSWER,
            "aliases": ["zorb"], "status": "approved", "tags": ["dark"]})
        self.assertEqual(created.status, 201, created.raw)
        rid = created.data()["id"]
        self.assertEqual(created.data()["answer"], ANSWER)

        # The UI shell and its assets are served, and the UI route list matches real routes.
        self.assertEqual(self.call(base, None, "GET", "/").status, 200)
        self.assertEqual(self.call(base, None, "GET", "/ui/app.js").status, 200)
        self.assertEqual(self.call(base, None, "GET", "/api/v1/riddles").status, 401)

        # AI: edit proposes a change, accept applies it, versions record the author.
        edit = self.call(base, admin_token, "POST", "/api/v1/ai/edit", {"riddle": rid, "action": "tighten"})
        self.assertEqual(edit.status, 200, edit.raw)
        change_id = edit.data()["id"]
        self.assertEqual(self.call(base, admin_token, "GET", f"/api/v1/riddles/{rid}").data()["text"],
                         "I hum in the dark and nobody sees my face.")
        self.assertEqual(self.call(base, admin_token, "POST", f"/api/v1/changes/{change_id}/accept").status, 200)
        self.assertEqual(self.call(base, admin_token, "GET", f"/api/v1/riddles/{rid}").data()["text"],
                         "I hum where no one looks.")
        versions = self.call(base, admin_token, "GET", f"/api/v1/riddles/{rid}/versions").data()
        self.assertTrue(versions[0]["author"].startswith("ai:"))

        # AI: rate, guesses, cast draft, generate and chat all work through the fake model.
        self.assertEqual(self.call(base, admin_token, "POST", "/api/v1/ai/rate", {"riddle": rid}).status, 200)
        guesses = self.call(base, admin_token, "POST", "/api/v1/ai/guesses", {"riddle": rid, "count": 2})
        self.assertEqual(guesses.data(), ["a clock", "a curtain"])
        cast = self.call(base, admin_token, "POST", "/api/v1/ai/cast", {"riddle": rid})
        self.assertEqual(cast.data()["loc"], "an empty hall")
        made = self.call(base, admin_token, "POST", "/api/v1/ai/generate", {"language": "en", "count": 1})
        self.assertEqual([r["status"] for r in made.data()], ["draft"])
        chat = self.call(base, admin_token, "POST", "/api/v1/chat", {"message": "hello", "riddle_id": rid})
        self.assertEqual(chat.data()["reply"], "Hello from the fake model.")
        self.assertGreater(self.call(base, admin_token, "GET", "/api/v1/stats").data()["ai_spend_today"], 0)

        # A video thread: next riddle, prompt-safe export, leak check, episode, posted. No answer anywhere.
        seen: list[Response] = []
        seen.append(self.call(base, thread, "GET", "/api/v1/riddles/next?language=en"))
        self.assertEqual(seen[0].data()["id"], rid)
        seen.append(self.call(base, thread, "GET", f"/api/v1/riddles/{rid}"))
        seen.append(self.call(base, thread, "GET", "/api/v1/riddles"))
        seen.append(self.call(base, thread, "GET", f"/api/v1/riddles/{rid}/versions"))
        seen.append(self.call(base, thread, "GET", f"/api/v1/riddles/{rid}/export"))
        seen.append(self.call(base, thread, "GET", f"/api/v1/riddles/{rid}/checks"))
        seen.append(self.call(base, thread, "GET", f"/api/v1/riddles/{rid}/cast"))
        seen.append(self.call(base, thread, "GET", "/api/v1/changes"))
        leak = self.call(base, thread, "POST", "/api/v1/leak-check", {"riddle": rid, "text": f"a caption: {ANSWER}"})
        self.assertFalse(leak.data()["ok"])
        seen.append(leak)
        episodes = f"/api/v1/riddles/{rid}/episodes"
        seen.append(self.call(base, thread, "POST", episodes, {"number": "1", "project_slug": "ep-1"}))
        seen.append(self.call(base, thread, "POST", f"{episodes}/1/posted", {"platforms": "tiktok"}))
        seen.append(self.call(base, thread, "PATCH", f"/api/v1/riddles/{rid}", {"text": "nope"}))
        seen.append(self.call(base, thread, "GET", "/api/v1/export/answers-md"))
        seen.append(self.call(base, thread, "POST", "/api/v1/ai/rate", {"riddle": rid}))
        self.assertEqual([r.status for r in seen[-3:]], [403, 403, 403])
        for r in seen:
            self.assertNotIn(ANSWER, r.raw)
            self.assertNotIn("zorb", r.raw.replace("zorbulon", ""))
        self.assertEqual(self.call(base, admin_token, "GET", f"/api/v1/riddles/{rid}").data()["status"], "used")

        # Soft delete is reversible through the API.
        self.call(base, admin_token, "DELETE", f"/api/v1/riddles/{rid}")
        self.assertEqual(self.call(base, admin_token, "GET", f"/api/v1/riddles/{rid}").status, 404)
        self.assertEqual(self.call(base, admin_token, "GET", f"/api/v1/riddles/{rid}?include_deleted=1").status, 200)
        self.assertEqual(self.call(base, admin_token, "POST", f"/api/v1/riddles/{rid}/undelete").status, 200)

        # Backup lands in the manager folder with owner-only permissions.
        backup = self.call(base, admin_token, "POST", "/api/v1/backup")
        self.assertEqual(backup.status, 200, backup.raw)
        files = list((self.home / "backups").glob("riddles-*.db"))
        self.assertTrue(files)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)

    def vault_env(self, passphrase: str = PASSPHRASE) -> dict[str, str]:
        return {**self.env, "RIDDLES_PASSPHRASE": passphrase}

    def test_vault_encrypts_the_database_and_locks_it(self) -> None:
        self.cli("add", "--language", "en", "--text", "I hum in the dark and nobody sees my face.", "--answer",
                 ANSWER, "--code", "X1", "--status", "approved")
        init = self.cli("vault", "init", env=self.vault_env())
        self.assertEqual(init.returncode, 0, init.stderr)
        self.assertNotIn(PASSPHRASE, init.stdout + init.stderr)
        self.assertNotIn(ANSWER.encode(), (self.home / "riddles.db").read_bytes())
        self.assertIn("vault: on", self.cli("vault", "status").stdout)
        locked = self.cli("list")
        self.assertEqual(locked.returncode, 1)
        self.assertIn("locked", locked.stderr)
        wrong = self.cli("list", env=self.vault_env("another long wrong phrase"))
        self.assertEqual(wrong.returncode, 1)
        self.assertIn("wrong passphrase", wrong.stderr)
        self.assertEqual(self.cli("list", env=self.vault_env()).returncode, 0)
        out = self.root / "answers.md"
        self.assertEqual(self.cli("export-answers-md", "--out", str(out), env=self.vault_env()).returncode, 0)
        self.assertIn(ANSWER, out.read_text())

    def test_sealed_files_round_trip_and_hide_the_text(self) -> None:
        self.cli("add", "--language", "en", "--text", "A line here for the vault.", "--answer", ANSWER, "--code", "X1")
        self.cli("vault", "init", env=self.vault_env())
        note = self.root / "note.txt"
        note.write_text(f"private note about {ANSWER}\n")
        sealed = self.cli("vault", "seal", str(note), env=self.vault_env())
        self.assertEqual(sealed.returncode, 0, sealed.stderr)
        blob = (self.root / "note.txt.enc").read_bytes()
        self.assertNotIn(ANSWER.encode(), blob)
        back = self.root / "back.txt"
        opened = self.cli("vault", "open", str(self.root / "note.txt.enc"), "--out", str(back), env=self.vault_env())
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertEqual(back.read_text(), note.read_text())
        self.assertNotEqual(self.cli("vault", "open", str(self.root / "note.txt.enc")).returncode, 0)

    def test_remote_mcp_needs_no_passphrase_and_no_database(self) -> None:
        self.cli("add", "--language", "en", "--text", "I hum in the dark and nobody sees my face.", "--answer",
                 ANSWER, "--code", "X1", "--status", "approved")
        self.cli("vault", "init", env=self.vault_env())
        self.env = self.vault_env()  # the server is the only process that knows the passphrase
        base, _admin = self.start_server()
        thread = self.thread_token_with(self.vault_env())
        thread_env = {k: v for k, v in os.environ.items() if k != "RIDDLES_PASSPHRASE"}
        thread_env.update({"PYTHONPATH": str(REPO), "RIDDLES_HOME": str(self.root / "nowhere"),
                           "RIDDLES_API_URL": base, "RIDDLES_TOKEN": thread})
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "next_riddle", "arguments": {"language": "en"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "check_text_for_leaks", "arguments": {"ref": "X1", "text": f"x {ANSWER}"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "get_answer", "arguments": {"ref": "X1"}}},
        ]
        out = self.cli("mcp", stdin="\n".join(json.dumps(r) for r in requests) + "\n", env=thread_env)
        self.assertEqual(out.returncode, 0, out.stderr)
        replies = [json.loads(line) for line in out.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4])
        self.assertNotIn(ANSWER, out.stdout + out.stderr)
        self.assertFalse(replies[1]["result"]["isError"])
        self.assertTrue(replies[3]["result"]["isError"])
        self.assertFalse((self.root / "nowhere").exists())

    def test_serve_refuses_a_non_loopback_host(self) -> None:
        out = self.cli("serve", "--host", "0.0.0.0", "--port", str(free_port()))
        self.assertEqual(out.returncode, 1)

    def test_mcp_process_gives_a_thread_riddles_but_never_answers(self) -> None:
        self.cli("add", "--language", "en", "--text", "I hum in the dark and nobody sees my face.", "--answer", ANSWER,
                 "--code", "X1", "--status", "approved")
        token = self.thread_token()
        env = {**self.env, "RIDDLES_TOKEN": token}
        def tool(call_id: int, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": call_id, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments}}

        calls: list[dict[str, Any]] = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "t", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            tool(3, "next_riddle", {"language": "en"}),
            tool(4, "get_prompt_safe_riddle", {"ref": "X1"}),
            tool(5, "check_text_for_leaks", {"ref": "X1", "text": f"x {ANSWER}"}),
            tool(6, "get_answer", {"ref": "X1"}),
            tool(7, "record_episode", {"ref": "X1", "number": "9"}),
            tool(8, "mark_posted", {"ref": "X1", "number": "9", "platforms": "tiktok"}),
        ]
        out = self.cli("mcp", stdin="\n".join(json.dumps(c) for c in calls) + "\n", env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        replies = [json.loads(line) for line in out.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4, 5, 6, 7, 8])
        self.assertNotIn(ANSWER, out.stdout)
        names = {t["name"] for t in replies[1]["result"]["tools"]}
        self.assertIn("next_riddle", names)
        self.assertNotIn("get_answer", names)
        self.assertNotIn("create_riddle", names)
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertFalse(replies[7]["result"]["isError"])
        self.assertEqual(self.cli("mcp", env=self.env).returncode, 2)  # no token
        deadline = time.time() + 5
        while time.time() < deadline and "used" not in self.cli("list", "--status", "used").stdout:
            time.sleep(0.2)
        self.assertIn("X1", self.cli("list", "--status", "used").stdout)


if __name__ == "__main__":
    unittest.main()
