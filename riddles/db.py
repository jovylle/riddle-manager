"""SQLite connection and schema. Only core.py (and tests) open the database.

Gotchas:
- The database holds private answers. It lives outside git: `$RIDDLES_HOME`, default
  `~/riddle-videos/manager/`. Never point it inside the repo.
- Schema changes go in MIGRATIONS as a new entry at the end. Never edit an old entry.
- Foreign keys are on. Timestamps are UTC ISO-8601 strings written by core.py.
"""
from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

DB_NAME = "riddles.db"

MIGRATIONS: list[str] = [
    """
    CREATE TABLE riddle (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL UNIQUE,
        language TEXT NOT NULL CHECK (language IN ('tl','en')),
        text TEXT NOT NULL,
        answer TEXT NOT NULL DEFAULT '',
        difficulty INTEGER CHECK (difficulty IS NULL OR difficulty BETWEEN 1 AND 5),
        theme TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'draft'
            CHECK (status IN ('draft','approved','in_production','used','retired')),
        source TEXT NOT NULL DEFAULT 'user' CHECK (source IN ('user','ai','import')),
        notes TEXT NOT NULL DEFAULT '',
        deleted INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE riddle_alias (
        riddle_id INTEGER NOT NULL REFERENCES riddle(id) ON DELETE CASCADE,
        alias TEXT NOT NULL,
        PRIMARY KEY (riddle_id, alias)
    );
    CREATE TABLE riddle_tag (
        riddle_id INTEGER NOT NULL REFERENCES riddle(id) ON DELETE CASCADE,
        tag TEXT NOT NULL,
        PRIMARY KEY (riddle_id, tag)
    );
    CREATE TABLE riddle_version (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        riddle_id INTEGER NOT NULL REFERENCES riddle(id) ON DELETE CASCADE,
        text TEXT NOT NULL,
        answer TEXT NOT NULL,
        author TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    );
    CREATE TABLE cast_member (
        riddle_id INTEGER PRIMARY KEY REFERENCES riddle(id) ON DELETE CASCADE,
        line TEXT NOT NULL DEFAULT '', loc TEXT NOT NULL DEFAULT '', pal TEXT NOT NULL DEFAULT '',
        victim TEXT NOT NULL DEFAULT '', vshort TEXT NOT NULL DEFAULT '',
        teller TEXT NOT NULL DEFAULT '', tshort TEXT NOT NULL DEFAULT '',
        mouth TEXT NOT NULL DEFAULT '', voice TEXT NOT NULL DEFAULT '', view TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE episode (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        riddle_id INTEGER NOT NULL REFERENCES riddle(id) ON DELETE CASCADE,
        number TEXT NOT NULL,
        project_slug TEXT NOT NULL DEFAULT '',
        language TEXT NOT NULL DEFAULT '',
        folder_path TEXT NOT NULL DEFAULT '',
        flow_account TEXT NOT NULL DEFAULT '',
        credits_spent REAL NOT NULL DEFAULT 0,
        final_path TEXT NOT NULL DEFAULT '',
        posted_at TEXT,
        platforms TEXT NOT NULL DEFAULT '',
        UNIQUE (riddle_id, number)
    );
    CREATE TABLE wrong_guess (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        riddle_id INTEGER NOT NULL REFERENCES riddle(id) ON DELETE CASCADE,
        text TEXT NOT NULL,
        UNIQUE (riddle_id, text)
    );
    CREATE TABLE leak_check (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        riddle_id INTEGER NOT NULL REFERENCES riddle(id) ON DELETE CASCADE,
        target TEXT NOT NULL,
        ok INTEGER NOT NULL,
        hit_count INTEGER NOT NULL,
        checked_by TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE pending_change (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        riddle_id INTEGER NOT NULL REFERENCES riddle(id) ON DELETE CASCADE,
        fields TEXT NOT NULL,
        author TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','accepted','rejected')),
        created_at TEXT NOT NULL,
        decided_at TEXT
    );
    CREATE TABLE chat_session (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL DEFAULT '',
        riddle_id INTEGER,
        created_at TEXT NOT NULL
    );
    CREATE TABLE chat_message (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id INTEGER NOT NULL REFERENCES chat_session(id) ON DELETE CASCADE,
        role TEXT NOT NULL CHECK (role IN ('user','assistant','tool')),
        content TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE ai_run (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        feature TEXT NOT NULL,
        model TEXT NOT NULL,
        tokens INTEGER NOT NULL DEFAULT 0,
        cost REAL NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    );
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE INDEX idx_riddle_status ON riddle(status, language, deleted);
    CREATE INDEX idx_version_riddle ON riddle_version(riddle_id);
    """,
    """
    ALTER TABLE cast_member ADD COLUMN accent TEXT NOT NULL DEFAULT '';
    ALTER TABLE cast_member ADD COLUMN lang TEXT NOT NULL DEFAULT ''
    """,
    # Chat sessions belong to the principal that opened them. Existing rows go to 'admin'.
    """
    ALTER TABLE chat_session ADD COLUMN owner TEXT NOT NULL DEFAULT 'admin'
    """,
    # leak_check is also the shared probe budget (core.py), and not every probe has a riddle: riddle_id may be NULL.
    """
    CREATE TABLE leak_check_new (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        riddle_id INTEGER REFERENCES riddle(id) ON DELETE CASCADE,
        target TEXT NOT NULL,
        ok INTEGER NOT NULL,
        hit_count INTEGER NOT NULL,
        checked_by TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    INSERT INTO leak_check_new (id, riddle_id, target, ok, hit_count, checked_by, created_at)
        SELECT id, riddle_id, target, ok, hit_count, checked_by, created_at FROM leak_check;
    DROP TABLE leak_check;
    ALTER TABLE leak_check_new RENAME TO leak_check;
    CREATE INDEX idx_leak_check_who ON leak_check(checked_by, created_at)
    """,
    # ai_run records which principal (token name) caused each call, for the per-token daily cap. Old rows go to 'admin'.
    """
    ALTER TABLE ai_run ADD COLUMN principal TEXT NOT NULL DEFAULT 'admin'
    """,
    # The probe budget counts words tested, not calls. Existing rows were one call each, so they count as 1 unit.
    """
    ALTER TABLE leak_check ADD COLUMN units INTEGER NOT NULL DEFAULT 1
    """,
    # A chat row (and a session title) is hidden or shown once, when it is written; `decided` = 1 marks that. Old rows
    # stay 0, so they are still compared with the current terms on every read. A proposal records the principal that
    # made it, for the cap on open proposals per principal.
    """
    ALTER TABLE chat_message ADD COLUMN decided INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE chat_session ADD COLUMN decided INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE pending_change ADD COLUMN principal TEXT NOT NULL DEFAULT ''
    """,
    # Lifetime counters per principal name that has no answers:read: stored free-text units and terms (answers and
    # aliases) added. The owner clears one with `token reset-quota`. A riddle records the principal that created it,
    # for the cap on riddles created per day (NULL for rows from before).
    """
    CREATE TABLE stored_quota (
        principal TEXT PRIMARY KEY,
        units INTEGER NOT NULL DEFAULT 0,
        terms INTEGER NOT NULL DEFAULT 0
    );
    ALTER TABLE riddle ADD COLUMN created_by TEXT
    """,
]


def home() -> Path:
    """Folder that holds the database, backups and tokens. Created on first use, owner-only."""
    path = Path(os.environ.get("RIDDLES_HOME") or Path.home() / "riddle-videos" / "manager").expanduser()
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(stat.S_IRWXU)
    return path


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open (and migrate) the database. `":memory:"` is allowed for tests."""
    target = ":memory:" if str(path) == ":memory:" else str(path or home() / DB_NAME)
    conn = sqlite3.connect(target, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if target != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        Path(target).chmod(stat.S_IRUSR | stat.S_IWUSR)
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    for number, script in enumerate(MIGRATIONS[current:], start=current + 1):
        conn.execute("BEGIN")
        try:
            for statement in script.split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {number}")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return len(MIGRATIONS)
