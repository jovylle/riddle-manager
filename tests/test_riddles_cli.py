"""Command line. Every riddle and answer here is a made-up fixture. RIDDLES_HOME always points at a temp folder."""
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from riddles import cli
from riddles.models import VIDEO_THREAD_SCOPES
from riddles.tokens import TokenStore

ANSWER = "zorbulon"


class TtyBuffer(io.StringIO):
    def isatty(self) -> bool:
        return True


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "manager"
        patcher = mock.patch.dict(os.environ, {"RIDDLES_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("RIDDLES_TOKEN", "RIDDLES_AI_CMD", "RIDDLES_AI_STRONG_CMD", "RIDDLES_LLM_BASE",
                     "RIDDLES_LLM_MODEL", "RIDDLES_LLM_STRONG_MODEL", "RIDDLES_LLM_KEY", "RIDDLES_LLM_KEY_FILE",
                     "RIDDLES_LLM_HOSTS"):
            os.environ.pop(name, None)

    def run_cli(self, *argv: str, stdin: str = "", tty: bool = False) -> tuple[int, str, str]:
        out: io.StringIO = TtyBuffer() if tty else io.StringIO()
        err = io.StringIO()
        with mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin)):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def add_riddle(self, code: str = "5", answer: str = ANSWER) -> None:
        code_added, out, _ = self.run_cli("add", "--language", "en", "--code", code, "--answer", answer,
                                          "--text", "I hum in the dark and nobody sees my face.")
        self.assertEqual(code_added, 0)
        self.assertIn(f"created {code}", out)

    def test_token_reset_quota_prints_a_count_only(self) -> None:
        self.run_cli("init")
        conn = cli.db.connect(self.home / "riddles.db")
        conn.execute("INSERT INTO stored_quota (principal, units, terms) VALUES ('ann', 37, 2)")
        conn.close()
        code, out, _ = self.run_cli("token", "reset-quota", "ann")
        self.assertEqual(code, 0)
        self.assertIn("37", out)
        code, out, _ = self.run_cli("token", "reset-quota", "ann")
        self.assertIn("cleared 0", out)

    def test_init_creates_the_database(self) -> None:
        code, out, _ = self.run_cli("init")
        self.assertEqual(code, 0)
        self.assertTrue((self.home / "riddles.db").exists())
        self.assertIn("ready:", out)

    def test_show_hides_the_answer_by_default(self) -> None:
        self.add_riddle()
        code, out, _ = self.run_cli("show", "5")
        self.assertEqual(code, 0)
        self.assertNotIn(ANSWER, out)
        self.assertIn("answer: hidden", out)

    def test_list_never_prints_the_answer(self) -> None:
        self.add_riddle()
        code, out, _ = self.run_cli("list", "--language", "en")
        self.assertEqual(code, 0)
        self.assertIn("total: 1", out)
        self.assertNotIn(ANSWER, out)

    def test_show_reveal_is_refused_when_not_a_terminal(self) -> None:
        self.add_riddle()
        code, out, err = self.run_cli("show", "5", "--reveal")
        self.assertEqual(code, 1)
        self.assertNotIn(ANSWER, out)
        self.assertIn("refusing", err)

    def test_show_reveal_prints_the_answer_on_a_terminal(self) -> None:
        self.add_riddle()
        code, out, _ = self.run_cli("show", "5", "--reveal", tty=True)
        self.assertEqual(code, 0)
        self.assertIn(f"answer: {ANSWER}", out)

    def test_check_text_reports_positions_without_the_term(self) -> None:
        self.add_riddle()
        code, out, _ = self.run_cli("check-text", "5", stdin=f"a {ANSWER} here")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "hits: 2-10")
        self.assertNotIn(ANSWER, out)
        _, clean, _ = self.run_cli("check-text", "5", stdin="nothing to see")
        self.assertEqual(clean.strip(), "ok")

    def test_edit_status_and_next(self) -> None:
        self.add_riddle()
        self.assertEqual(self.run_cli("status", "5", "approved")[0], 0)
        code, out, _ = self.run_cli("next", "--language", "en")
        self.assertEqual(code, 0)
        self.assertIn("code: 5", out)
        self.assertEqual(self.run_cli("edit", "5", "--notes", "fake note")[0], 0)

    def test_token_create_prints_once_and_list_hides_the_hash(self) -> None:
        code, out, err = self.run_cli("token", "create", "--name", "reader", "--scopes", "riddles:read")
        self.assertEqual(code, 0)
        token = out.strip()
        self.assertTrue(token.startswith("rm_"))
        self.assertIn("shown once", err)
        _, listing, _ = self.run_cli("token", "list")
        self.assertIn("reader", listing)
        self.assertNotIn(token, listing)
        entry_id = listing.split("\t")[0]
        self.assertIsNotNone(TokenStore(self.home / "tokens.json").verify(token))
        self.assertEqual(self.run_cli("token", "revoke", entry_id)[0], 0)
        self.assertIsNone(TokenStore(self.home / "tokens.json").verify(token))
        _, after, _ = self.run_cli("token", "list")
        self.assertIn("revoked", after)

    def test_video_thread_token_gets_only_the_video_scopes(self) -> None:
        code, out, _ = self.run_cli("token", "create", "--name", "video", "--video-thread")
        self.assertEqual(code, 0)
        principal = TokenStore(self.home / "tokens.json").verify(out.strip())
        assert principal is not None
        self.assertEqual(principal.scopes, frozenset(VIDEO_THREAD_SCOPES))
        self.assertNotIn("answers:read", principal.scopes)

    def test_token_create_needs_exactly_one_scope_choice(self) -> None:
        self.assertEqual(self.run_cli("token", "create", "--name", "nothing")[0], 2)
        self.assertEqual(self.run_cli("token", "create", "--name", "both", "--scopes", "riddles:read",
                                      "--video-thread")[0], 2)

    def test_export_answers_md_defaults_to_private_folder_not_stdout(self) -> None:
        self.add_riddle()
        code, out, _ = self.run_cli("export-answers-md")
        self.assertEqual(code, 0)
        self.assertNotIn(ANSWER, out)
        target = self.home / "exports" / "answers.md"
        self.assertIn(ANSWER, target.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_export_answers_md_custom_out(self) -> None:
        self.add_riddle()
        target = Path(self.tmp.name) / "custom" / "answers.md"
        self.assertEqual(self.run_cli("export-answers-md", "--out", str(target))[0], 0)
        self.assertTrue(target.exists())

    def test_export_cast_json_default_location(self) -> None:
        self.add_riddle(code="T01")
        self.assertEqual(self.run_cli("cast-set", "T01", "line=fake line", "loc=attic")[0], 0)
        code, out, _ = self.run_cli("export-cast-json", "--series", "t")
        self.assertEqual(code, 0)
        self.assertNotIn(ANSWER, out)
        target = self.home / "exports" / "cast-t-series.json"
        data: dict[str, Any] = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(data["cast"]["t01"]["loc"], "attic")

    def test_serve_refuses_non_loopback_hosts(self) -> None:
        code, _, err = self.run_cli("serve", "--host", "0.0.0.0")
        self.assertEqual(code, 1)
        self.assertIn("loopback", err)

    def test_mcp_exits_2_without_a_token(self) -> None:
        code, _, err = self.run_cli("mcp")
        self.assertEqual(code, 2)
        self.assertIn("RIDDLES_TOKEN", err)

    def test_mcp_exits_2_with_an_invalid_token(self) -> None:
        os.environ["RIDDLES_TOKEN"] = "rm_not-a-real-token"
        self.assertEqual(self.run_cli("mcp")[0], 2)

    def test_ai_commands_need_configuration(self) -> None:
        self.add_riddle()
        code, _, err = self.run_cli("ai-rate", "5")
        self.assertEqual(code, 1)
        self.assertIn("not configured", err)

    def test_usage_errors_exit_2(self) -> None:
        self.assertEqual(self.run_cli()[0], 2)
        self.assertEqual(self.run_cli("show")[0], 2)
        self.add_riddle()
        self.assertEqual(self.run_cli("edit", "5")[0], 2)
        self.assertEqual(self.run_cli("cast-set", "5", "notapair")[0], 2)

    def test_dry_run_import_writes_nothing(self) -> None:
        videos = Path(self.tmp.name) / "videos"
        videos.mkdir()
        (videos / "answers.md").write_text(
            "# Riddle answers (private)\n\n| Episode | Riddle | Answer |\n|---|---|---|\n"
            f"| 1 | A made up line for the dry run. | {ANSWER} |\n"
            "| 2 | Another fake line for the dry run. | fakeword |\n", encoding="utf-8")
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        code, out, _ = self.run_cli("import", "--videos-dir", str(videos), "--cast-dir", str(empty), "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("created: 2", out)
        self.assertNotIn(ANSWER, out)
        self.assertFalse((self.home / "riddles.db").exists())


if __name__ == "__main__":
    unittest.main()
