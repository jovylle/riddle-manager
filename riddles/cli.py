"""Command line for the Riddle Manager. Acts as admin, except `mcp`, which acts as the RIDDLES_TOKEN principal.

Gotchas:
- Exit codes: 0 ok, 1 error (message on stderr), 2 usage or a missing or invalid token for `mcp`.
- `show --reveal` prints the answer only on a terminal. Export commands write files, never stdout.
- `serve` refuses any host that is not loopback. `api` and `mcp` are imported only when their command runs.
- AI needs either RIDDLES_LLM_BASE + RIDDLES_LLM_MODEL (Anthropic Messages API, see make_ai) or the
  command backend RIDDLES_AI_CMD (cheap model) with optional RIDDLES_AI_STRONG_CMD.
"""
from __future__ import annotations

import argparse
import ctypes
import getpass
import ipaddress
import json
import os
import platform
import socket
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import db, exporters, importers, remote, vault
from .ai import EDIT_ACTIONS, Ai
from .backend import cli_backend, messages_backend, valid_session_header
from .core import Core
from .models import (
    STATUSES,
    VIDEO_THREAD_SCOPES,
    Invalid,
    NotFound,
    Principal,
    RiddleError,
    admin,
)
from .tokens import TokenStore

DEFAULT_VIDEOS = Path.home() / "riddle-videos"
DEFAULT_CAST = Path.home() / "foreAcn" / "lab" / "t3-flow-video-assistant" / "formats" / "horror-riddle"
DEFAULT_PORT = 8765
AUTH_ENV = "RIDDLES_TOKEN"
API_URL_ENV = "RIDDLES_API_URL"


class Usage(Exception):
    """Bad arguments that argparse did not catch. Exit code 2."""


# ---- plumbing -------------------------------------------------------------------------------


def _ask_passphrase(prompt: str, confirm: bool = False, env_name: str = "") -> str:
    """The passphrase from the environment, or typed in a terminal. Never from an argument."""
    if env_name:
        given = os.environ.get(env_name)
        if given:
            return given
    elif (found := vault.passphrase_from_env()) is not None:
        return found
    if not sys.stdin.isatty():
        raise RiddleError(
            "the vault is locked: set RIDDLES_PASSPHRASE or RIDDLES_PASSPHRASE_FILE, or run in a terminal")
    typed = getpass.getpass(prompt)
    if confirm and getpass.getpass("Again: ") != typed:
        raise Invalid("the two passphrases do not match")
    return typed


@contextmanager
def _database(memory: bool = False) -> Iterator[Core]:
    conn = db.connect(":memory:" if memory else db.home() / db.DB_NAME)
    try:
        header = Core.read_vault_header(conn)
        unlocked = vault.Vault.unlock(_ask_passphrase("Vault passphrase: "), header) if header else None
        yield Core(conn, unlocked)
    finally:
        conn.close()


def _tokens() -> TokenStore:
    return TokenStore(db.home() / "tokens.json")


def _resolve(core: Core, value: str) -> int | str:
    """A ref is a code first. A number that is not a code is a database id."""
    try:
        core.get_riddle(admin(), value, include_deleted=True)
        return value
    except NotFound:
        if value.isdigit():
            return int(value)
        raise


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, 0o600)


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _read_key_file(path: Path) -> str:
    """The key from a file only the owner can read. A group- or world-readable file is refused."""
    try:
        with path.open("rb") as fh:
            info = os.fstat(fh.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_mode & 0o177) != 0:
                raise RiddleError(f"{path} must be a regular file with mode 600 or stricter (chmod 600 FILE)")
            text = fh.read().decode("utf-8").strip()
    except OSError as exc:
        raise RiddleError(f"cannot read RIDDLES_LLM_KEY_FILE: {exc.strerror or 'unknown error'}") from None
    except UnicodeDecodeError:
        raise RiddleError("RIDDLES_LLM_KEY_FILE is not UTF-8 text") from None
    if not text:
        raise RiddleError("RIDDLES_LLM_KEY_FILE is empty")
    return text


def _llm_key() -> str:
    key_file = _env("RIDDLES_LLM_KEY_FILE")
    return _read_key_file(Path(key_file)) if key_file else _env("RIDDLES_LLM_KEY")


def _http_ai(core: Core) -> Ai:
    """AI through an Anthropic Messages API endpoint. Both tiers use it unless RIDDLES_LLM_STRONG_MODEL is set."""
    base, model = _env("RIDDLES_LLM_BASE"), _env("RIDDLES_LLM_MODEL")
    if not base or not model:
        raise RiddleError("the model endpoint needs both RIDDLES_LLM_BASE and RIDDLES_LLM_MODEL")
    key = _llm_key()
    if not key:
        raise RiddleError("the model endpoint needs a key: set RIDDLES_LLM_KEY_FILE (mode 600) or RIDDLES_LLM_KEY")
    hosts = frozenset(part.strip().lower() for part in _env("RIDDLES_LLM_HOSTS").split(",") if part.strip())
    if not hosts:
        raise RiddleError("set RIDDLES_LLM_HOSTS to the host of RIDDLES_LLM_BASE (comma-separated)")
    session_header = _env("RIDDLES_LLM_SESSION_HEADER")
    if session_header and not valid_session_header(session_header):
        raise RiddleError("RIDDLES_LLM_SESSION_HEADER must be 1 to 64 letters, digits or hyphens, and not a header "
                          "the client sets (for example x-opencode-session)")
    strong_model = _env("RIDDLES_LLM_STRONG_MODEL")
    try:
        cheap = messages_backend(base, model, key, hosts, session_header=session_header)
        strong = (messages_backend(base, strong_model, key, hosts, session_header=session_header)
                  if strong_model else None)
    except ValueError as exc:
        raise RiddleError(f"RIDDLES_LLM_BASE refused: {exc}") from None
    return Ai(core, cheap, strong, model_name=model, remote=True)


def _public_mode() -> bool:
    """RIDDLES_PUBLIC_HOSTS is set: the server is published, so answers must never reach a model that is not local."""
    return bool(_env("RIDDLES_PUBLIC_HOSTS"))


def make_ai(core: Core) -> Ai | None:
    if _env("RIDDLES_LLM_BASE") or _env("RIDDLES_LLM_MODEL"):
        return _http_ai(core)
    cheap = _env("RIDDLES_AI_CMD")
    if not cheap:
        return None
    if _public_mode() and _env("RIDDLES_AI_CMD_LOCAL") != "1":
        # A command backend gets answers in some prompts. If RIDDLES_LLM_BASE is missing or mistyped this fallback
        # would send them to whatever the command talks to, so a published server needs the owner's explicit word.
        raise RiddleError("RIDDLES_PUBLIC_HOSTS is set, so RIDDLES_AI_CMD is refused unless RIDDLES_AI_CMD_LOCAL=1 "
                          "says it runs a local model; check RIDDLES_LLM_BASE and RIDDLES_LLM_MODEL")
    strong = _env("RIDDLES_AI_STRONG_CMD")
    return Ai(core, cli_backend(cheap), cli_backend(strong) if strong else None)


def make_chat(core: Core, ai: Ai | None) -> Any:
    if ai is None:
        return None
    from .chat import Chat  # written separately; imported only when a chat is wanted

    return Chat(core, ai)


def _require_ai(core: Core) -> Ai:
    ai = make_ai(core)
    if ai is None:
        raise RiddleError("AI is not configured: set RIDDLES_LLM_BASE and RIDDLES_LLM_MODEL, or RIDDLES_AI_CMD")
    return ai


def _print_row(row: dict[str, Any]) -> None:
    for key in ("id", "code", "language", "status", "difficulty", "source", "theme", "notes"):
        print(f"{key}: {row.get(key) if row.get(key) is not None else ''}")
    print(f"tags: {', '.join(row.get('tags', []))}")
    print(f"text: {row['text']}")
    if "answer" in row:
        print(f"answer: {row['answer']}")
    else:
        print("answer: hidden (show --reveal in a terminal)" if row.get("has_answer") else "answer: none")


def _print_report(report: dict[str, Any]) -> None:
    for key in sorted(report):
        value = report[key]
        if isinstance(value, list):
            print(f"{key}: {len(value)}")
        else:
            print(f"{key}: {value}")
    for warning in report.get("warnings", []):
        print(f"warning: {warning}")


# ---- riddle commands ------------------------------------------------------------------------


def cmd_init(_: argparse.Namespace) -> int:
    with _database():
        pass
    print(f"ready: {db.home() / db.DB_NAME}")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    with _database(memory=args.dry_run) as core:
        report = importers.import_all(core, admin(), Path(args.videos_dir), Path(args.cast_dir))
    if args.dry_run:
        print("dry run (in-memory database, nothing saved)")
    _print_report(report)
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    path = Path(args.answers_md) if args.answers_md else DEFAULT_VIDEOS / "answers.md"
    with _database() as core:
        counts = importers.verify_against(core, admin(), path)
    for key, value in counts.items():
        print(f"{key}: {value}")
    return 0 if counts["mismatched"] == 0 and counts["missing_in_db"] == 0 else 1


def cmd_list(args: argparse.Namespace) -> int:
    with _database() as core:
        page = core.list_riddles(admin(), language=args.language, status=args.status, tag=args.tag, q=args.q,
                                 limit=args.limit)
    print(f"total: {page['total']}")
    for item in page["items"]:
        preview = str(item["text"]).replace("\n", " / ")[:60]
        print(f"{item['id']}\t{item['code']}\t{item['language']}\t{item['status']}\t{preview}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    if args.reveal and not sys.stdout.isatty():
        raise RiddleError("refusing to print the answer: stdout is not a terminal")
    with _database() as core:
        row = core.get_riddle(admin(), _resolve(core, args.ref), include_deleted=True)
    if not args.reveal:
        row.pop("answer", None)
        row.pop("aliases", None)
    _print_row(row)
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    tags = [t for t in (args.tags or "").split(",") if t.strip()]
    with _database() as core:
        row = core.create_riddle(admin(), language=args.language, text=args.text, code=args.code or "",
                                 answer=args.answer or "", tags=tags, status=args.status, source="user")
    print(f"created {row['code']} (id {row['id']})")
    return 0


def cmd_edit(args: argparse.Namespace) -> int:
    fields = {"text": args.text, "answer": args.answer, "difficulty": args.difficulty, "status": args.status,
              "theme": args.theme, "notes": args.notes}
    changes = {k: v for k, v in fields.items() if v is not None}
    if not changes:
        raise Usage("edit needs at least one of --text --answer --difficulty --status --theme --notes")
    with _database() as core:
        row = core.update_riddle(admin(), _resolve(core, args.ref), changes)
    print(f"updated {row['code']}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    with _database() as core:
        row = core.set_status(admin(), _resolve(core, args.ref), args.status)
    print(f"{row['code']} is now {row['status']}")
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    with _database() as core:
        row = core.delete_riddle(admin(), _resolve(core, args.ref))
    print(f"deleted {row['code']}")
    return 0


def cmd_next(args: argparse.Namespace) -> int:
    with _database() as core:
        row = core.next_riddle(admin(), args.language)
    if row is None:
        print("none")
        return 0
    print(f"code: {row['code']}")
    print(f"text: {row['text']}")
    return 0


def cmd_check_text(args: argparse.Namespace) -> int:
    text = sys.stdin.read()
    with _database() as core:
        result = core.check_text(admin(), _resolve(core, args.ref), text)
    if result["ok"]:
        print("ok")
    else:
        print("hits: " + ", ".join(f"{h['start']}-{h['end']}" for h in result["hits"]))
    return 0


def cmd_cast(args: argparse.Namespace) -> int:
    with _database() as core:
        cast = core.get_cast(admin(), _resolve(core, args.ref))
    for key, value in cast.items():
        print(f"{key}: {value}")
    return 0


def cmd_cast_set(args: argparse.Namespace) -> int:
    values: dict[str, str] = {}
    for pair in args.pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise Usage(f"expected key=value, got '{pair}'")
        values[key] = value
    with _database() as core:
        core.set_cast(admin(), _resolve(core, args.ref), values)
    print(f"cast updated: {', '.join(sorted(values))}")
    return 0


def cmd_episode(args: argparse.Namespace) -> int:
    fields: dict[str, Any] = {}
    if args.slug is not None:
        fields["project_slug"] = args.slug
    if args.flow_account is not None:
        fields["flow_account"] = args.flow_account
    if args.credits is not None:
        fields["credits_spent"] = args.credits
    if args.final_path is not None:
        fields["final_path"] = args.final_path
    with _database() as core:
        ref = _resolve(core, args.ref)
        core.record_episode(admin(), ref, args.number, **fields)
        code = core.get_riddle(admin(), ref)["code"]
    print(f"episode {args.number} recorded for {code}")
    return 0


def cmd_mark_posted(args: argparse.Namespace) -> int:
    with _database() as core:
        core.mark_posted(admin(), _resolve(core, args.ref), args.number, args.platforms)
    print(f"episode {args.number} marked posted on {args.platforms}")
    return 0


def cmd_export_answers_md(args: argparse.Namespace) -> int:
    with _database() as core:
        text = exporters.export_answers_md(core, admin())
    path = Path(args.out) if args.out else db.home() / "exports" / "answers.md"
    _write_private(path, text)
    print(f"wrote {path}")
    return 0


def cmd_export_cast_json(args: argparse.Namespace) -> int:
    with _database() as core:
        data = exporters.export_cast_json(core, admin(), args.series)
    path = Path(args.out) if args.out else db.home() / "exports" / f"cast-{args.series}-series.json"
    _write_private(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    print(f"wrote {path}")
    return 0


def cmd_backup(_: argparse.Namespace) -> int:
    with _database() as core:
        path = core.backup(admin(), db.home() / "backups")
    print(f"backup: {path}")
    return 0


# ---- vault ----------------------------------------------------------------------------------

def cmd_vault_status(_: argparse.Namespace) -> int:
    conn = db.connect(db.home() / db.DB_NAME)
    try:
        header = Core.read_vault_header(conn)
    finally:
        conn.close()
    print("vault: on (answers are encrypted)" if header else "vault: off (answers are stored as plain text)")
    return 0


def cmd_vault_init(_: argparse.Namespace) -> int:
    conn = db.connect(db.home() / db.DB_NAME)
    try:
        if Core.read_vault_header(conn):
            raise RiddleError("the vault is already on; use `vault rekey` to change the passphrase")
        new = vault.Vault.create(_ask_passphrase("New vault passphrase: ", confirm=True))
        sealed = Core(conn).enable_vault(admin(), new)
    finally:
        conn.close()
    print(f"vault on: {sealed} values encrypted. Keep the passphrase safe: without it the answers cannot be read.")
    return 0


def cmd_vault_rekey(_: argparse.Namespace) -> int:
    with _database() as core:
        new = vault.Vault.create(_ask_passphrase("New passphrase: ", confirm=True, env_name="RIDDLES_NEW_PASSPHRASE"))
        count = core.rekey(admin(), new)
    print(f"re-encrypted {count} values under the new passphrase")
    return 0


def _sealed_path(path: Path, suffix: str, out: str | None) -> Path:
    target = Path(out) if out else path.with_name(path.name + suffix) if suffix else path.with_suffix(".out")
    if target.exists():
        raise RiddleError(f"{target} already exists; choose another --out")
    return target


def cmd_vault_seal(args: argparse.Namespace) -> int:
    source = Path(args.file)
    with _database() as core:
        header = core.vault_header()
        if header is None:
            raise RiddleError("the vault is off; run `vault init` first")
        key = vault.Vault.unlock(_ask_passphrase("Vault passphrase: "), header)
    target = _sealed_path(source, ".enc", args.out)
    target.write_bytes(key.seal_bytes(source.read_bytes()))
    target.chmod(0o600)
    print(f"wrote {target}")
    return 0


def cmd_vault_open(args: argparse.Namespace) -> int:
    source = Path(args.file)
    if not args.out:
        raise RiddleError("--out is required: decrypted text is never printed")
    with _database() as core:
        header = core.vault_header()
        if header is None:
            raise RiddleError("the vault is off")
        key = vault.Vault.unlock(_ask_passphrase("Vault passphrase: "), header)
    target = _sealed_path(source, "", args.out)
    target.write_bytes(key.open_bytes(source.read_bytes()))
    target.chmod(0o600)
    print(f"wrote {target}")
    return 0


# ---- tokens, server, MCP --------------------------------------------------------------------


def cmd_token_create(args: argparse.Namespace) -> int:
    if args.video_thread == bool(args.scopes):
        raise Usage("token create needs exactly one of --scopes a,b or --video-thread")
    scopes = tuple(VIDEO_THREAD_SCOPES) if args.video_thread else tuple(
        s.strip() for s in args.scopes.split(",") if s.strip())
    token, entry_id = _tokens().create(args.name, scopes)
    print(token)
    print(f"warning: token id {entry_id} is shown once. Store it now; it cannot be recovered.", file=sys.stderr)
    return 0


def cmd_token_list(_: argparse.Namespace) -> int:
    for item in _tokens().list_tokens():
        state = "revoked" if item.get("revoked") else "active"
        print(f"{item['id']}\t{item['name']}\t{','.join(item['scopes'])}\t{state}\t{item['created_at']}")
    return 0


def cmd_token_revoke(args: argparse.Namespace) -> int:
    _tokens().revoke(args.id)
    print(f"revoked {args.id}")
    return 0


def cmd_token_reset_quota(args: argparse.Namespace) -> int:
    """Clear the stored-text quota of one token name (see Core.reset_quota). Prints a count only."""
    with _database() as core:
        print(f"cleared {core.reset_quota(admin(), args.name)} stored units for that name")
    return 0


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _daily_backup(core: Core) -> None:
    """Back up now if the newest backup is over a day old, then check again every hour while serving."""
    folder = db.home() / "backups"
    core.backup_if_due(admin(), folder)

    def loop() -> None:
        while True:
            time.sleep(3600)
            try:
                core.backup_if_due(admin(), folder)
            except OSError as exc:
                print(f"backup failed: {exc.__class__.__name__}", file=sys.stderr)

    threading.Thread(target=loop, daemon=True, name="riddles-backup").start()


def _launchd_socket(name: str = "Listeners") -> socket.socket | None:
    """The listening socket launchd holds for this job's Sockets key, or None when launchd did not start us.
    Calls launch_activate_socket in libSystem through ctypes, so no dependency is added."""
    if platform.system() != "Darwin":
        return None
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.launch_activate_socket.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.POINTER(ctypes.c_int)),
                                           ctypes.POINTER(ctypes.c_size_t)]
    lib.launch_activate_socket.restype = ctypes.c_int
    lib.free.argtypes = [ctypes.c_void_p]
    fds = ctypes.POINTER(ctypes.c_int)()
    count = ctypes.c_size_t(0)
    if lib.launch_activate_socket(name.encode(), ctypes.byref(fds), ctypes.byref(count)) != 0 or count.value == 0:
        return None
    returned = [fds[i] for i in range(count.value)]
    # The array was allocated by launchd; the descriptors it names stay open until we close them.
    lib.free(fds)
    if len(returned) != 1:
        # serve accepts one listener. Keeping the others open would leave sockets that serve nothing.
        for fd in returned:
            os.close(fd)
        raise RuntimeError(f"launchd returned {len(returned)} listeners for {name!r}; serve accepts one")
    return socket.socket(fileno=returned[0])


def _require_loopback_listener(sock: socket.socket) -> None:
    """Refuse an inherited listener that is not bound to loopback. Closes it before raising."""
    host = str(sock.getsockname()[0])
    if sock.family == socket.AF_INET and host.startswith("127."):
        return
    if sock.family == socket.AF_INET6 and host == "::1":
        return
    sock.close()
    family = {socket.AF_INET: "IPv4", socket.AF_INET6: "IPv6"}.get(sock.family, "non-IP")
    raise RiddleError(f"launchd gave serve a non-loopback {family} listener ({host}); serve only listens on loopback")


def cmd_serve(args: argparse.Namespace) -> int:
    if not _is_loopback(args.host):
        raise RiddleError(f"refusing to serve on {args.host}: only loopback hosts (127.0.0.1, ::1, localhost)")
    from . import api, mcp

    # Read once, here: the tunnel's public host names, and whether CF-Connecting-IP is trusted (behind the tunnel only).
    public_hosts = api.parse_public_hosts(_env("RIDDLES_PUBLIC_HOSTS"))
    trust_proxy = _env("RIDDLES_TRUST_PROXY") == "1"
    # Under launchd the listening socket comes from the plist's Sockets key, so the host and port come from there.
    listen = _launchd_socket()
    if listen is not None:
        _require_loopback_listener(listen)
    tokens = _tokens()
    # The UI login token has every scope, answers:read included. It exists only for a local session: when the
    # server is published no such token is issued, so no client through the tunnel can ever hold one.
    token = None if _public_mode() else tokens.issue_ephemeral("ui-admin")
    shown = {"localhost": "127.0.0.1", "::1": "[::1]"}.get(args.host, args.host)
    port = int(listen.getsockname()[1]) if listen is not None else args.port
    with _database() as core:
        ai = make_ai(core)
        chat = make_chat(core, ai)
        _daily_backup(core)

        def mcp_http(body: bytes, who: Principal) -> tuple[int, bytes]:
            return mcp.handle_http(body, who, core, ai)

        if token is None:
            print(f"http://{shown}:{port}/ (public mode: no UI login token; make one with `riddles token create`)",
                  flush=True)
        else:
            link = f"http://{shown}:{port}/#token={token}"
            # RIDDLES_UI_LINK_FILE keeps the login link out of stdout, which a launchd job would write to a log.
            if link_file := _env("RIDDLES_UI_LINK_FILE"):
                _write_private(Path(link_file).expanduser(), link + "\n")
            else:
                print(link, flush=True)
        api.serve(core, tokens, ai, chat, args.host, port, DEFAULT_VIDEOS, DEFAULT_CAST, mcp_handler=mcp_http,
                  public_hosts=public_hosts, trust_proxy=trust_proxy, listen_socket=listen,
                  idle_exit=args.idle_exit)
    return 0


def cmd_mcp(_: argparse.Namespace) -> int:
    """Run the MCP server. With RIDDLES_API_URL set it talks to the running `serve` over HTTP, so it needs
    no database file and no vault passphrase (this is the mode video threads should use)."""
    from . import mcp

    token = os.environ.get(AUTH_ENV, "")
    api_url = os.environ.get(API_URL_ENV, "")
    if api_url:
        if not token:
            print(f"error: {AUTH_ENV} is missing", file=sys.stderr)
            return 2
        who = remote.fetch_principal(api_url, token)
        mcp.run(remote.RemoteCore(api_url, token), who, remote.RemoteAi(api_url, token))
        return 0
    principal = _tokens().verify(token) if token else None
    if principal is None:
        print(f"error: {AUTH_ENV} is missing or not a valid token", file=sys.stderr)
        return 2
    with _database() as core:
        mcp.run(core, principal, make_ai(core))
    return 0


def cmd_ai_edit(args: argparse.Namespace) -> int:
    with _database() as core:
        ai = _require_ai(core)
        change = ai.edit(admin(), _resolve(core, args.ref), args.action, args.selection)
    print(json.dumps(change, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_ai_generate(args: argparse.Namespace) -> int:
    with _database() as core:
        ai = _require_ai(core)
        drafts = ai.generate(admin(), language=args.language, count=args.count, theme=args.theme or "",
                             difficulty=args.difficulty)
    shown = [{k: v for k, v in d.items() if k not in ("answer", "aliases")} for d in drafts]  # answers stay in the db
    print(json.dumps(shown, ensure_ascii=False, indent=2, default=str))
    return 0


def cmd_ai_rate(args: argparse.Namespace) -> int:
    with _database() as core:
        ai = _require_ai(core)
        rating = ai.rate(admin(), _resolve(core, args.ref))
    print(json.dumps(rating, ensure_ascii=False, indent=2, default=str))
    return 0


# ---- parser ---------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="riddles", description="Riddle Manager (local, private answers).")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, handler: Callable[[argparse.Namespace], int], help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        p.set_defaults(func=handler)
        return p

    add("init", cmd_init, "create the database")

    p = add("import", cmd_import, "import answers, cast files and episode folders (read only)")
    p.add_argument("--videos-dir", default=str(DEFAULT_VIDEOS))
    p.add_argument("--cast-dir", default=str(DEFAULT_CAST))
    p.add_argument("--dry-run", action="store_true", help="import into memory and print counts only")

    p = add("verify", cmd_verify, "compare answers.md with the database (counts only)")
    p.add_argument("--answers-md", default=None)

    p = add("list", cmd_list, "list riddles")
    p.add_argument("--language", choices=("tl", "en"))
    p.add_argument("--status", choices=STATUSES)
    p.add_argument("--tag")
    p.add_argument("-q", dest="q")
    p.add_argument("--limit", type=int, default=100)

    p = add("show", cmd_show, "show one riddle")
    p.add_argument("ref")
    p.add_argument("--reveal", action="store_true", help="print the answer (terminal only)")

    p = add("add", cmd_add, "add a riddle")
    p.add_argument("--language", required=True, choices=("tl", "en"))
    p.add_argument("--text", required=True)
    p.add_argument("--answer")
    p.add_argument("--code")
    p.add_argument("--tags", help="comma separated")
    p.add_argument("--status", default="draft", choices=STATUSES)

    p = add("edit", cmd_edit, "edit a riddle")
    p.add_argument("ref")
    p.add_argument("--text")
    p.add_argument("--answer")
    p.add_argument("--difficulty", type=int)
    p.add_argument("--status", choices=STATUSES)
    p.add_argument("--theme")
    p.add_argument("--notes")

    p = add("status", cmd_status, "set a riddle's status")
    p.add_argument("ref")
    p.add_argument("status", choices=STATUSES)

    p = add("delete", cmd_delete, "soft-delete a riddle")
    p.add_argument("ref")

    p = add("next", cmd_next, "next approved riddle")
    p.add_argument("--language", choices=("tl", "en"))

    p = add("check-text", cmd_check_text, "check stdin for the answer; prints ok or hit positions")
    p.add_argument("ref")

    p = add("cast", cmd_cast, "show a riddle's cast")
    p.add_argument("ref")

    p = add("cast-set", cmd_cast_set, "set cast fields, e.g. loc=attic")
    p.add_argument("ref")
    p.add_argument("pairs", nargs="+", metavar="key=value")

    p = add("episode", cmd_episode, "record an episode for a riddle")
    p.add_argument("ref")
    p.add_argument("number")
    p.add_argument("--slug")
    p.add_argument("--flow-account")
    p.add_argument("--credits", type=float)
    p.add_argument("--final-path")

    p = add("mark-posted", cmd_mark_posted, "record that an episode was posted (posts nothing)")
    p.add_argument("ref")
    p.add_argument("number")
    p.add_argument("platforms")

    p = add("export-answers-md", cmd_export_answers_md, "write answers.md (never to stdout)")
    p.add_argument("--out")

    p = add("export-cast-json", cmd_export_cast_json, "write cast JSON for one series")
    p.add_argument("--series", required=True, choices=("t", "e"))
    p.add_argument("--out")

    add("backup", cmd_backup, "copy the database into <home>/backups")

    token = sub.add_parser("token", help="manage bearer tokens")
    token_sub = token.add_subparsers(dest="token_command", required=True, metavar="ACTION")
    p = token_sub.add_parser("create", help="create a token (printed once)")
    p.set_defaults(func=cmd_token_create)
    p.add_argument("--name", required=True)
    p.add_argument("--scopes", default="", help="comma separated")
    p.add_argument("--video-thread", action="store_true", help="riddles:read and episodes:write only")
    p = token_sub.add_parser("list", help="list tokens (no hashes)")
    p.set_defaults(func=cmd_token_list)
    p = token_sub.add_parser("revoke", help="revoke a token by id")
    p.set_defaults(func=cmd_token_revoke)
    p.add_argument("id")
    p = token_sub.add_parser("reset-quota", help="clear the stored-text quota of a token name (admin)")
    p.set_defaults(func=cmd_token_reset_quota)
    p.add_argument("name")

    p = add("serve", cmd_serve, "run the local web UI and REST API (loopback only)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--idle-exit", type=float, default=0, metavar="SECONDS",
                   help="stop after this many idle seconds with no open connection (0 = never; default 0)")

    add("mcp", cmd_mcp, f"run the MCP server over stdio (token in {AUTH_ENV}; {API_URL_ENV} uses a running serve)")

    vault_cmd = sub.add_parser("vault", help="encrypt the answers with a passphrase")
    vault_sub = vault_cmd.add_subparsers(dest="vault_command", required=True, metavar="ACTION")
    p = vault_sub.add_parser("status", help="is answer encryption on?")
    p.set_defaults(func=cmd_vault_status)
    p = vault_sub.add_parser("init", help="turn encryption on (passphrase from env or typed twice)")
    p.set_defaults(func=cmd_vault_init)
    p = vault_sub.add_parser("rekey", help="change the passphrase (new one from RIDDLES_NEW_PASSPHRASE or typed)")
    p.set_defaults(func=cmd_vault_rekey)
    p = vault_sub.add_parser("seal", help="encrypt a file with the vault key (FILE.enc)")
    p.set_defaults(func=cmd_vault_seal)
    p.add_argument("file")
    p.add_argument("--out")
    p = vault_sub.add_parser("open", help="decrypt a sealed file into --out (never printed)")
    p.set_defaults(func=cmd_vault_open)
    p.add_argument("file")
    p.add_argument("--out", required=True)

    p = add("ai-edit", cmd_ai_edit, "AI edit: propose a pending change")
    p.add_argument("ref")
    p.add_argument("action", choices=tuple(EDIT_ACTIONS))
    p.add_argument("--selection")

    p = add("ai-generate", cmd_ai_generate, "AI generate draft riddles")
    p.add_argument("--language", required=True, choices=("tl", "en"))
    p.add_argument("--count", type=int, default=5)
    p.add_argument("--theme")
    p.add_argument("--difficulty", type=int)

    p = add("ai-rate", cmd_ai_rate, "AI rate a riddle")
    p.add_argument("ref")

    return parser


def main(argv: list[str]) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    try:
        handler: Callable[[argparse.Namespace], int] = args.func
        return handler(args)
    except Usage as exc:
        print(f"usage: {exc}", file=sys.stderr)
        return 2
    except RiddleError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
