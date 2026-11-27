"""Vault encryption of answers. Passphrases and answers here are made-up fixtures."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from riddles import vault as vault_module
from riddles.core import Core
from riddles.db import connect
from riddles.models import Conflict, Forbidden, Invalid, admin, with_scopes
from riddles.vault import PREFIX, Vault, is_sealed, passphrase_from_env

PASS = "correct horse battery fixture"
OTHER = "a different long fixture phrase"
ANSWER = "zorbulon"
ALIAS = "zorb"
LINE = "I hum in the dark and nobody sees my face."

VAULT = Vault.create(PASS)  # scrypt is slow on purpose; derive once for the whole module
NEW_VAULT = Vault.create(OTHER)
OPEN: list[sqlite3.Connection] = []


def tearDownModule() -> None:
    for conn in OPEN:
        conn.close()


def dump(conn: sqlite3.Connection) -> str:
    return "\n".join(conn.iterdump())


class VaultUnitTests(unittest.TestCase):
    def test_round_trip_and_empty_stays_empty(self) -> None:
        sealed = VAULT.seal("a secret")
        self.assertTrue(sealed.startswith(PREFIX))
        self.assertNotIn("secret", sealed)
        self.assertEqual(VAULT.open(sealed), "a secret")
        self.assertEqual(VAULT.seal(""), "")
        self.assertEqual(VAULT.open(""), "")

    def test_each_seal_uses_a_fresh_nonce(self) -> None:
        self.assertNotEqual(VAULT.seal("same"), VAULT.seal("same"))

    def test_unicode_and_long_values(self) -> None:
        text = "Ang bahay na walang pinto, ñandú " * 80
        self.assertEqual(VAULT.open(VAULT.seal(text)), text)

    def test_unsealed_text_passes_through_open(self) -> None:
        self.assertEqual(VAULT.open("plain"), "plain")
        self.assertFalse(is_sealed("plain"))

    def test_tampering_is_detected(self) -> None:
        sealed = VAULT.seal("a secret")
        flipped = sealed[:-3] + ("A" if sealed[-3] != "A" else "B") + sealed[-2:]
        with self.assertRaises((Forbidden, Invalid)):
            VAULT.open(flipped)
        with self.assertRaises(Invalid):
            VAULT.open(PREFIX + "AAAA")

    def test_wrong_passphrase_is_refused_at_unlock(self) -> None:
        self.assertEqual(Vault.unlock(PASS, VAULT.header).open(VAULT.seal("x y z")), "x y z")
        with self.assertRaises(Forbidden):
            Vault.unlock(OTHER, VAULT.header)

    def test_a_value_sealed_by_another_vault_fails_its_check(self) -> None:
        with self.assertRaises(Forbidden):
            NEW_VAULT.open(VAULT.seal("a secret"))

    def test_short_passphrase_is_rejected(self) -> None:
        with self.assertRaises(Invalid):
            Vault.create("too short")

    def test_header_holds_no_key_material_or_passphrase(self) -> None:
        text = str(VAULT.header)
        self.assertNotIn(PASS, text)
        self.assertEqual(set(VAULT.header), {"version", "kdf", "n", "r", "p", "salt", "check"})

    def test_damaged_header_is_invalid(self) -> None:
        with self.assertRaises(Invalid):
            Vault.unlock(PASS, {"salt": "zz"})

    def test_files_round_trip_and_reject_other_formats(self) -> None:
        blob = VAULT.seal_bytes(b"line one\nline two\n")
        self.assertTrue(blob.startswith(vault_module.MAGIC))
        self.assertNotIn(b"line one", blob)
        self.assertEqual(VAULT.open_bytes(blob), b"line one\nline two\n")
        with self.assertRaises(Invalid):
            VAULT.open_bytes(b"not sealed")

    def test_passphrase_from_env_and_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "pass"
            file.write_text(PASS + "\nsecond line\n", encoding="utf-8")
            file.chmod(0o600)
            with mock.patch.dict(os.environ, {"RIDDLES_PASSPHRASE_FILE": str(file)}, clear=False):
                os.environ.pop("RIDDLES_PASSPHRASE", None)
                self.assertEqual(passphrase_from_env(), PASS)
                file.chmod(0o644)
                with self.assertRaises(Forbidden):
                    passphrase_from_env()
            with mock.patch.dict(os.environ, {"RIDDLES_PASSPHRASE": OTHER}, clear=False):
                self.assertEqual(passphrase_from_env(), OTHER)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(passphrase_from_env())


class CoreVaultTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = connect(":memory:")
        OPEN.append(self.conn)
        self.core = Core(self.conn)
        self.boss = admin()
        self.video = with_scopes("video-thread", ("riddles:read", "episodes:write"))
        self.rid = int(self.core.create_riddle(self.boss, language="en", text=LINE, answer=ANSWER, aliases=[ALIAS],
                                               status="approved")["id"])
        self.core.update_riddle(self.boss, self.rid, {"answer": ANSWER, "aliases": [ALIAS], "difficulty": 3})
        ai = with_scopes("ai", ("riddles:read", "ai:use"))
        self.change = self.core.propose_change(ai, self.rid, {"answer": "newword", "difficulty": 2}, "r", "ai:x")

    def test_enable_encrypts_everything_and_reads_still_work(self) -> None:
        self.assertIn(ANSWER, dump(self.conn))
        sealed = self.core.enable_vault(self.boss, VAULT)
        self.assertGreaterEqual(sealed, 4)
        raw = dump(self.conn)
        self.assertNotIn(ANSWER, raw)
        self.assertNotIn(ALIAS, raw.replace("zorbulon", ""))
        self.assertNotIn("newword", raw)
        row = self.conn.execute("SELECT answer FROM riddle WHERE id = ?", (self.rid,)).fetchone()
        self.assertTrue(row["answer"].startswith(PREFIX))
        got = self.core.get_riddle(self.boss, self.rid)
        self.assertEqual((got["answer"], got["aliases"], got["has_answer"]), (ANSWER, [ALIAS], True))
        self.assertNotIn("answer", self.core.get_riddle(self.video, self.rid))
        self.assertEqual(self.core.get_change(self.boss, self.change["id"])["fields"]["answer"], "newword")

    def test_checks_redaction_and_ai_still_see_the_answer_inside_the_core(self) -> None:
        self.core.enable_vault(self.boss, VAULT)
        hit = self.core.check_text(self.video, self.rid, f"leaky {ANSWER}")
        self.assertFalse(hit["ok"])
        self.assertEqual(self.core.scrub_for(self.video, self.rid, f"it is {ANSWER}"), "it is [hidden]")
        self.assertEqual(self.core.secret_for_ai(self.boss, self.rid), (ANSWER, [ALIAS]))
        with self.assertRaises(Conflict):
            self.core.update_riddle(self.boss, self.rid, {"theme": ANSWER})
        self.assertTrue(self.core.answer_exists(self.boss, ANSWER))

    def test_writes_after_enable_are_sealed(self) -> None:
        self.core.enable_vault(self.boss, VAULT)
        other = self.core.create_riddle(self.boss, language="en", text="Another fresh line about stairs.",
                                        answer="wrenlight", aliases=["wren"])
        self.core.update_riddle(self.boss, other["id"], {"answer": "kestrel"})
        raw = dump(self.conn)
        for plain in ("wrenlight", "kestrel", "'wren'"):
            self.assertNotIn(plain, raw)
        self.assertEqual(self.core.get_riddle(self.boss, other["id"])["answer"], "kestrel")

    def test_versions_and_restore_work_with_a_vault(self) -> None:
        self.core.enable_vault(self.boss, VAULT)
        self.core.update_riddle(self.boss, self.rid, {"answer": "changed", "aliases": [], "theme": "", "notes": ""})
        versions = self.core.versions(self.boss, self.rid)
        self.assertEqual(next(v["answer"] for v in versions), "changed")
        self.core.restore_version(self.boss, self.rid, versions[-1]["id"])
        self.assertEqual(self.core.get_riddle(self.boss, self.rid)["answer"], ANSWER)
        self.assertNotIn(ANSWER, dump(self.conn))

    def test_pending_change_accept_works_with_a_vault(self) -> None:
        self.core.enable_vault(self.boss, VAULT)
        self.core.accept_change(self.boss, self.change["id"])
        got = self.core.get_riddle(self.boss, self.rid)
        self.assertEqual((got["answer"], got["difficulty"]), ("newword", 2))

    def test_reopening_needs_the_right_vault(self) -> None:
        self.core.enable_vault(self.boss, VAULT)
        with self.assertRaises(Forbidden):
            Core(self.conn)
        with self.assertRaises(Forbidden):
            Core(self.conn, NEW_VAULT)
        again = Core(self.conn, Vault.unlock(PASS, VAULT.header))
        self.assertEqual(again.get_riddle(self.boss, self.rid)["answer"], ANSWER)

    def test_enable_twice_conflicts(self) -> None:
        self.core.enable_vault(self.boss, VAULT)
        with self.assertRaises(Conflict):
            self.core.enable_vault(self.boss, NEW_VAULT)

    def test_enable_needs_answer_and_write_scope(self) -> None:
        with self.assertRaises(Forbidden):
            self.core.enable_vault(self.video, VAULT)

    def test_rekey_moves_everything_to_the_new_passphrase(self) -> None:
        self.core.enable_vault(self.boss, VAULT)
        self.core.rekey(self.boss, NEW_VAULT)
        with self.assertRaises(Forbidden):
            Core(self.conn, Vault.unlock(PASS, VAULT.header))
        fresh = Core(self.conn, Vault.unlock(OTHER, NEW_VAULT.header))
        self.assertEqual(fresh.get_riddle(self.boss, self.rid)["answer"], ANSWER)
        self.assertEqual(fresh.get_change(self.boss, self.change["id"])["fields"]["answer"], "newword")
        self.assertNotIn(ANSWER, dump(self.conn))

    def test_rekey_without_a_vault_conflicts(self) -> None:
        with self.assertRaises(Conflict):
            self.core.rekey(self.boss, NEW_VAULT)

    def test_a_backup_of_an_encrypted_database_has_no_plain_answer(self) -> None:
        self.core.enable_vault(self.boss, VAULT)
        with tempfile.TemporaryDirectory() as tmp:
            target = self.core.backup(self.boss, Path(tmp))
            data = target.read_bytes()
            self.assertNotIn(ANSWER.encode(), data)
            self.assertIn(LINE.encode(), data)  # the riddle line itself is not secret


if __name__ == "__main__":
    unittest.main()
