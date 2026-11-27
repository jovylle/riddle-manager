"""Importers and exporters. Every riddle, answer and cast line here is a made-up fixture written to a temp folder."""
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from riddles import exporters, importers
from riddles.core import Core
from riddles.db import connect
from riddles.models import Invalid, admin

PREAMBLE = "# Riddle answers (private)\n\nNever paste from this file into a prompt.\n\n"
HEADER = "| Episode | Riddle | Answer |\n|---|---|---|\n"
ROW_1 = "| 1 | I hum where the lanterns hang and never sleep. | zorbulon |\n"
ROW_2 = "| 2 | Pale things drift past a \\| window at dusk. | wrenlight |\n"
ROW_T1 = "| T01 | Ang bahay na walang pinto, ng sa gabi ay tahimik. | morrowmist |\n"
FOOTER = "\nKeep this file out of git.\n"
ANSWERS = PREAMBLE + HEADER + ROW_1 + ROW_2 + ROW_T1 + FOOTER
NOUN_SECRET = "NOUNSECRET-7431"
CAST_FIELDS = ("line", "loc", "pal", "victim", "vshort", "teller", "tshort", "mouth", "voice", "view")
T01 = {"line": "Ang bahay na walang pinto, ng sa gabi ay tahimik.", "loc": "fake attic", "pal": "rust",
       "victim": "none", "vshort": "none", "teller": "a lamp", "tshort": "lamp", "mouth": "closed",
       "voice": "whisper", "view": "from below"}
T02 = dict(T01, line="A second fake line for the tagalog cast.")
E01 = {"line": "I wait under the stairs where the light stops.", "loc": "fake cellar", "pal": "grey",
       "victim": "none", "vshort": "none", "teller": "a doll", "tshort": "doll", "mouth": "shut",
       "voice": "flat", "view": "low", "accent": "none", "lang": "en"}


def write_source(root: Path, answers: str = ANSWERS) -> tuple[Path, Path]:
    videos = root / "videos"
    cast = root / "cast"
    (videos / "episodes" / "1").mkdir(parents=True)
    (videos / "episodes" / "01-tl").mkdir(parents=True)
    (videos / "episodes" / "9").mkdir(parents=True)
    (videos / "episodes" / "audio").mkdir(parents=True)
    cast.mkdir(parents=True)
    (videos / "answers.md").write_text(answers, encoding="utf-8")
    (videos / "episodes" / "1" / "episode.json").write_text(
        json.dumps({"episode": "1", "flow_user": 7, "noun": NOUN_SECRET, "clips": []}), encoding="utf-8")
    (videos / "episodes" / "01-tl" / "episode.json").write_text(
        json.dumps({"episode": "1", "flow_user": 8, "noun": NOUN_SECRET}), encoding="utf-8")
    (cast / "cast-t-series.json").write_text(
        json.dumps({"style": "fake tagalog style", "cast": {"t01": T01, "t02": T02}}), encoding="utf-8")
    (cast / "cast-e-series.json").write_text(
        json.dumps({"style": "fake english style", "cast": {"e01": E01}}), encoding="utf-8")
    return videos, cast


class ImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.videos, self.cast = write_source(self.root)
        self.core = Core(connect(":memory:"))
        self.addCleanup(self.core.conn.close)
        self.who = admin()

    def import_all(self) -> dict[str, Any]:
        return importers.import_all(self.core, self.who, self.videos, self.cast)

    def test_statuses_follow_episode_folders(self) -> None:
        self.import_all()
        self.assertEqual(self.core.get_riddle(self.who, "1")["status"], "approved")
        self.assertEqual(self.core.get_riddle(self.who, "2")["status"], "draft")
        self.assertEqual(self.core.get_riddle(self.who, "T01")["status"], "approved")
        self.assertEqual(self.core.get_riddle(self.who, "T02")["status"], "draft")
        self.assertEqual(self.core.get_riddle(self.who, "E01")["status"], "draft")

    def test_languages_and_cast_created_riddles(self) -> None:
        self.import_all()
        self.assertEqual(self.core.get_riddle(self.who, "T01")["language"], "tl")
        self.assertEqual(self.core.get_riddle(self.who, "1")["language"], "en")
        e01 = self.core.get_riddle(self.who, "E01")
        self.assertEqual(e01["language"], "en")
        self.assertEqual(e01["text"], E01["line"])
        self.assertEqual(e01["answer"], "")

    def test_cast_is_stored_and_style_kept(self) -> None:
        self.import_all()
        cast = self.core.get_cast(self.who, "T01")
        self.assertEqual({f: cast[f] for f in CAST_FIELDS}, T01)
        exported = exporters.export_cast_json(self.core, self.who, "t")
        self.assertEqual(exported["style"], "fake tagalog style")
        self.assertEqual(exported["cast"]["t01"], T01)
        self.assertEqual(sorted(exported["cast"]), ["t01", "t02"])

    def test_english_cast_keeps_accent_and_lang(self) -> None:
        report = self.import_all()
        cast = self.core.get_cast(self.who, "E01")
        self.assertEqual((cast["accent"], cast["lang"]), (E01["accent"], E01["lang"]))
        exported = exporters.export_cast_json(self.core, self.who, "e")["cast"]["e01"]
        self.assertEqual(exported, E01)
        self.assertFalse([w for w in report["warnings"] if "not stored" in w])

    def test_episode_records_only_the_safe_fields(self) -> None:
        report = self.import_all()
        episodes = self.core.episodes(self.who, "1")
        self.assertEqual(len(episodes), 1)
        self.assertEqual(episodes[0]["flow_account"], "7")
        self.assertEqual(episodes[0]["project_slug"], "1")
        self.assertTrue(str(episodes[0]["folder_path"]).endswith("/episodes/1"))
        self.assertEqual(self.core.episodes(self.who, "T01")[0]["language"], "tl")
        self.assertEqual(report["unmatched_folders"], ["9"])
        self.assertEqual(report["skipped_folders"], ["audio"])

    def test_episode_json_noun_never_reaches_the_database(self) -> None:
        self.import_all()
        dump = "\n".join(self.core.conn.iterdump())
        self.assertNotIn(NOUN_SECRET, dump)

    def test_second_run_changes_nothing(self) -> None:
        self.import_all()
        versions = self.core.conn.execute("SELECT COUNT(*) FROM riddle_version").fetchone()[0]
        riddles = self.core.conn.execute("SELECT COUNT(*) FROM riddle").fetchone()[0]
        report = self.import_all()
        self.assertEqual((report["created"], report["updated"], report["conflicts"]), (0, 0, 0))
        self.assertEqual(self.core.conn.execute("SELECT COUNT(*) FROM riddle_version").fetchone()[0], versions)
        self.assertEqual(self.core.conn.execute("SELECT COUNT(*) FROM riddle").fetchone()[0], riddles)

    def test_edited_fields_are_never_overwritten(self) -> None:
        self.import_all()
        self.core.update_riddle(self.who, "2", {"text": "A line the manager rewrote by hand."})
        report = self.import_all()
        self.assertEqual(report["conflicts"], 1)
        self.assertEqual(report["conflict_codes"], ["2"])
        self.assertEqual(self.core.get_riddle(self.who, "2")["text"], "A line the manager rewrote by hand.")
        self.assertEqual(self.core.get_riddle(self.who, "2")["answer"], "wrenlight")

    def test_empty_fields_are_filled(self) -> None:
        self.core.create_riddle(self.who, language="en", code="2", text="Pale things drift past a window at dusk.")
        report = importers.import_answers_md(self.core, self.who, self.videos / "answers.md")
        self.assertEqual(report["updated"], 1)
        self.assertEqual(self.core.get_riddle(self.who, "2")["answer"], "wrenlight")

    def test_round_trip_reproduces_the_file_byte_for_byte(self) -> None:
        importers.import_answers_md(self.core, self.who, self.videos / "answers.md")
        self.assertEqual(exporters.export_answers_md(self.core, self.who), ANSWERS)

    def test_verify_counts(self) -> None:
        self.import_all()
        self.assertEqual(importers.verify_against(self.core, self.who, self.videos / "answers.md"),
                         {"rows": 3, "matched": 3, "mismatched": 0, "missing_in_db": 0, "skipped": 0})
        self.core.update_riddle(self.who, "2", {"answer": "changed"})
        counts = importers.verify_against(self.core, self.who, self.videos / "answers.md")
        self.assertEqual((counts["matched"], counts["mismatched"]), (2, 1))
        extra = self.root / "extra.md"
        row_d9 = "| D09 | A made up line with no riddle yet. | fakeword |\n"
        extra.write_text(PREAMBLE + HEADER + ROW_1 + ROW_2 + ROW_T1 + row_d9 + FOOTER, encoding="utf-8")
        self.assertEqual(importers.verify_against(self.core, self.who, extra)["missing_in_db"], 1)

    def test_bad_rows_are_warnings_by_row_number_and_reports_hold_no_text(self) -> None:
        bad = PREAMBLE + HEADER + ROW_2 + "| bad code! | Pale riddle text here. | glassfish |\n" + \
            "| 3 | 1 | 2 | 3 |\n" + "| 4 | | fakeword |\n"
        videos, _cast = write_source(self.root / "bad", answers=bad)
        report = importers.import_answers_md(self.core, self.who, videos / "answers.md")
        self.assertIn("row 2: invalid code", report["warnings"])
        self.assertIn("row 3: expected 3 cells", report["warnings"])
        self.assertIn("row 4: empty riddle text, skipped", report["warnings"])
        blob = json.dumps(report)
        for secret in ("Pale", "wrenlight", "glassfish", "fakeword"):
            self.assertNotIn(secret, blob)

    def test_report_holds_no_riddle_text_or_answers(self) -> None:
        report = self.import_all()
        blob = json.dumps(report)
        for secret in ("zorbulon", "wrenlight", "morrowmist", "lanterns", "attic", NOUN_SECRET):
            self.assertNotIn(secret, blob)

    def test_guess_language(self) -> None:
        self.assertEqual(importers.guess_language("T01", "I hum in the dark."), "tl")
        self.assertEqual(importers.guess_language("7", "Ang bahay ko ay may ilaw ng mga bituin."), "tl")
        self.assertEqual(importers.guess_language("2", "I hum where the lanterns hang."), "en")
        self.assertEqual(importers.guess_language("2-tl", "I hum where the lanterns hang."), "tl")

    def test_escaped_pipe_round_trips(self) -> None:
        importers.import_answers_md(self.core, self.who, self.videos / "answers.md")
        self.assertEqual(self.core.get_riddle(self.who, "2")["text"], "Pale things drift past a | window at dusk.")

    def test_missing_table_header_is_refused(self) -> None:
        path = self.root / "plain.md"
        path.write_text("no table here\n", encoding="utf-8")
        with self.assertRaises(Invalid):
            importers.import_answers_md(self.core, self.who, path)


if __name__ == "__main__":
    unittest.main()
