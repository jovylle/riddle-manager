"""Passphrase-based encryption for riddle answers (ADR 0004). Standard library only.

Design:
- The passphrase goes through scrypt (hashlib) with a random salt. Output: 32 bytes for encryption and 32
  for authentication.
- Encryption is HMAC-SHA256 in counter mode (a PRF-based stream cipher) with a random 16-byte nonce per value.
  Authentication is encrypt-then-MAC: HMAC-SHA256 over a version tag, the nonce and the ciphertext, checked
  with a constant-time compare before anything is decrypted.
- A sealed text value is `rm1:` plus URL-safe base64 of nonce, ciphertext and tag. Sealed files use the same
  bytes with the `RMV1` magic.

Gotchas:
- This is not a hardened product. There is no AES here because the standard library has none. If a reviewer
  wants AES-GCM, replace this module; nothing else knows the format.
- The salt, scrypt cost and a key check live in `vault.json` next to the database. They are not secret.
- A weak passphrase is the real risk once the database or a sealed file leaves your machine. `MIN_PASSPHRASE`
  is a floor, not a recommendation. Use a long random phrase.
- The passphrase is never stored by this module. `passphrase_from_env` reads RIDDLES_PASSPHRASE or the file
  named by RIDDLES_PASSPHRASE_FILE (must not be readable by group or others).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from .models import Forbidden, Invalid

PREFIX = "rm1:"
MAGIC = b"RMV1"
MIN_PASSPHRASE = 12
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
NONCE = 16
TAG = 32
CHECK_LABEL = b"riddle-manager vault check"


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(key, b"ctr" + nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def _derive(passphrase: str, salt: bytes, n: int, r: int, p: int) -> tuple[bytes, bytes]:
    material = hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=64,
                              maxmem=256 * 1024 * 1024)
    return material[:32], material[32:]


class Vault:
    def __init__(self, enc_key: bytes, mac_key: bytes, header: dict[str, Any]) -> None:
        self._enc, self._mac, self._header = enc_key, mac_key, header

    # ---- creating and unlocking -----------------------------------------------------------

    @classmethod
    def create(cls, passphrase: str) -> Vault:
        """A new vault with a fresh random salt. Refuses short passphrases."""
        if len(passphrase) < MIN_PASSPHRASE:
            raise Invalid(f"the passphrase must be at least {MIN_PASSPHRASE} characters")
        salt = secrets.token_bytes(16)
        enc, mac = _derive(passphrase, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
        check = hmac.new(mac, CHECK_LABEL, hashlib.sha256).hexdigest()
        header: dict[str, Any] = {"version": 1, "kdf": "scrypt", "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P,
                                  "salt": salt.hex(), "check": check}
        return cls(enc, mac, header)

    @classmethod
    def unlock(cls, passphrase: str, header: dict[str, Any]) -> Vault:
        """Derive the keys from a stored header. A wrong passphrase raises Forbidden."""
        try:
            salt = bytes.fromhex(str(header["salt"]))
            enc, mac = _derive(passphrase, salt, int(header["n"]), int(header["r"]), int(header["p"]))
            expected = str(header["check"])
        except (KeyError, ValueError) as exc:
            raise Invalid("the vault header is damaged") from exc
        if not hmac.compare_digest(hmac.new(mac, CHECK_LABEL, hashlib.sha256).hexdigest(), expected):
            raise Forbidden("wrong passphrase")
        return cls(enc, mac, dict(header))

    @property
    def header(self) -> dict[str, Any]:
        return dict(self._header)

    # ---- sealing --------------------------------------------------------------------------

    def _seal_raw(self, data: bytes) -> bytes:
        nonce = secrets.token_bytes(NONCE)
        cipher = bytes(a ^ b for a, b in zip(data, _keystream(self._enc, nonce, len(data)), strict=True))
        tag = hmac.new(self._mac, b"v1" + nonce + cipher, hashlib.sha256).digest()
        return nonce + cipher + tag

    def _open_raw(self, blob: bytes) -> bytes:
        if len(blob) < NONCE + TAG:
            raise Invalid("sealed value is too short")
        nonce, cipher, tag = blob[:NONCE], blob[NONCE:-TAG], blob[-TAG:]
        expected = hmac.new(self._mac, b"v1" + nonce + cipher, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            raise Forbidden("sealed value failed its integrity check (wrong passphrase or damaged data)")
        return bytes(a ^ b for a, b in zip(cipher, _keystream(self._enc, nonce, len(cipher)), strict=True))

    def seal(self, text: str) -> str:
        """Encrypt a string. An empty string stays empty so 'no answer' is still visible as such."""
        if not text:
            return ""
        return PREFIX + base64.urlsafe_b64encode(self._seal_raw(text.encode("utf-8"))).decode("ascii")

    def open(self, value: str) -> str:
        """Decrypt a sealed string. A value without the prefix is returned unchanged (not yet migrated)."""
        if not value.startswith(PREFIX):
            return value
        try:
            blob = base64.urlsafe_b64decode(value[len(PREFIX):].encode("ascii"))
        except ValueError as exc:
            raise Invalid("sealed value is not valid base64") from exc
        return self._open_raw(blob).decode("utf-8")

    def seal_bytes(self, data: bytes) -> bytes:
        return MAGIC + self._seal_raw(data)

    def open_bytes(self, blob: bytes) -> bytes:
        if not blob.startswith(MAGIC):
            raise Invalid("not a sealed file")
        return self._open_raw(blob[len(MAGIC):])


def is_sealed(value: str) -> bool:
    return value.startswith(PREFIX)


def passphrase_from_env() -> str | None:
    """RIDDLES_PASSPHRASE, else the first line of the file named by RIDDLES_PASSPHRASE_FILE, else None."""
    direct = os.environ.get("RIDDLES_PASSPHRASE")
    if direct:
        return direct
    path = os.environ.get("RIDDLES_PASSPHRASE_FILE")
    if not path:
        return None
    file = Path(path).expanduser()
    if file.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise Forbidden("the passphrase file must be readable by its owner only (chmod 600)")
    lines = file.read_text(encoding="utf-8").splitlines()
    return lines[0] if lines else None
