# 0004. Encrypt answers at rest with a passphrase vault (standard library only)

Status: accepted, 2026-11-27.

The answers were guarded by software only: any process running as the owner could open `riddles.db` and read them. The repo is also going public, so the design must hold when everyone can read the code.

Decision:
- `riddles/vault.py` encrypts the answer, every alias, every stored version of the answer and every pending change. The riddle line, cast, notes and tags are not encrypted (the line is spoken in a public video).
- Key: scrypt (N=32768, r=8, p=1, random 16-byte salt) from a passphrase of at least 12 characters. The salt, cost and a key check are stored in the database (`meta`) and are not secret.
- Cipher: HMAC-SHA256 in counter mode with a random 16-byte nonce per value, then HMAC-SHA256 over version, nonce and ciphertext (encrypt-then-MAC, checked in constant time first). The Python standard library has no AES, and ADR 0002 forbids a dependency. The module is small and isolated, so it can be swapped for AES-GCM later without touching any other module.
- Opening an encrypted database without the passphrase fails with "locked". The passphrase comes from `RIDDLES_PASSPHRASE`, a mode-600 file named by `RIDDLES_PASSPHRASE_FILE`, or a terminal prompt. It is never an argument and never stored.
- Only the `serve` process holds the passphrase. Video threads run `mcp` with `RIDDLES_API_URL` and a scoped token, so they never see the passphrase or the database file (`riddles/remote.py`).
- `vault seal` and `vault open` encrypt a file (for example an `answers.md` export) with the same key, so it can sit safely in a public repo or a cloud folder.

Consequences:
- Safe to publish this repo and to back up `riddles.db`: the answers inside are ciphertext.
- The strength of everything is the strength of the passphrase. A published database or sealed file can be attacked offline forever. Use a long random passphrase.
- A lost passphrase means lost answers. Keep the plain `answers.md` the video threads already use until you trust the vault.
- The construction is standard (PRF in counter mode plus encrypt-then-MAC) but home-made. It has had no outside review. That is the main reason to replace it with AES-GCM if a dependency is ever allowed.
