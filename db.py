"""SQLite storage for session notes.

Schema notes (these four choices are what make the stretch goals cheap):
  - `notes` are append-only child rows, not one growing blob on `sessions`.
    Incremental summarization needs to know *which* notes are new.
  - `summaries` are versioned and record `covers_through_seq`, so staleness is
    computable (`max(notes.seq) > covers_through_seq`) and history is kept.
  - `summaries.body_json` sits next to `body_text`, so structured output is
    additive rather than a migration.
  - `sessions.user_id` exists from day one, so per-user ownership is a filter.
"""

import os
import sqlite3
from datetime import datetime, timezone

DB_PATH = os.environ.get("NOTES_DB", "notes.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id),
    title      TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    seq        INTEGER NOT NULL,
    text       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (session_id, seq)
);

CREATE TABLE IF NOT EXISTS summaries (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id         INTEGER NOT NULL REFERENCES sessions(id),
    covers_through_seq INTEGER NOT NULL,
    body_text          TEXT NOT NULL,
    body_json          TEXT,
    model              TEXT NOT NULL,
    created_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_notes_session ON notes(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_summaries_session ON summaries(session_id, id);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


# --- users -----------------------------------------------------------------

def list_users() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY name").fetchall()
    return [dict(r) for r in rows]


def create_user(name: str) -> dict:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO users (name, created_at) VALUES (?, ?)", (name, now())
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


def get_user_by_name(name: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()
    return dict(row) if row else None


# --- sessions --------------------------------------------------------------

def create_session(user_id: int, title: str) -> dict:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO sessions (user_id, title, created_at) VALUES (?, ?, ?)",
            (user_id, title, now()),
        )
        row = conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
    return dict(row)


def list_sessions(user_id: int | None = None) -> list[dict]:
    """Metadata + a short preview only. Never inline full raw text here — the
    payload would grow without bound as sessions accumulate notes."""
    sql = """
        SELECT s.id, s.title, s.user_id, s.created_at,
               u.name                       AS user_name,
               COUNT(n.id)                  AS note_count,
               MAX(n.created_at)            AS last_note_at,
               COALESCE(MAX(n.seq), 0)      AS max_seq,
               (SELECT substr(text, 1, 140) FROM notes
                 WHERE session_id = s.id ORDER BY seq LIMIT 1) AS preview,
               (SELECT created_at FROM summaries
                 WHERE session_id = s.id ORDER BY id DESC LIMIT 1) AS last_summary_at,
               (SELECT covers_through_seq FROM summaries
                 WHERE session_id = s.id ORDER BY id DESC LIMIT 1) AS covers_through_seq
          FROM sessions s
          JOIN users u ON u.id = s.user_id
          LEFT JOIN notes n ON n.session_id = s.id
    """
    params: tuple = ()
    if user_id is not None:
        sql += " WHERE s.user_id = ?"
        params = (user_id,)
    sql += " GROUP BY s.id ORDER BY COALESCE(MAX(n.created_at), s.created_at) DESC"

    with connect() as conn:
        rows = conn.execute(sql, params).fetchall()

    out = []
    for r in rows:
        d = dict(r)
        covered = d.pop("covers_through_seq")
        d["is_stale"] = covered is not None and d["max_seq"] > covered
        d["has_summary"] = covered is not None
        out.append(d)
    return out


def get_session(session_id: int) -> dict | None:
    with connect() as conn:
        s = conn.execute(
            """SELECT s.*, u.name AS user_name FROM sessions s
                 JOIN users u ON u.id = s.user_id WHERE s.id = ?""",
            (session_id,),
        ).fetchone()
        if s is None:
            return None
        notes = conn.execute(
            "SELECT * FROM notes WHERE session_id = ? ORDER BY seq", (session_id,)
        ).fetchall()
        summary = conn.execute(
            "SELECT * FROM summaries WHERE session_id = ? ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()

    notes = [dict(n) for n in notes]
    max_seq = notes[-1]["seq"] if notes else 0
    summary = dict(summary) if summary else None

    return {
        "session": dict(s),
        "notes": notes,
        "summary": summary,
        "max_seq": max_seq,
        # Computed, never stored — a stored flag goes wrong the moment a note
        # lands. The UI shows "covers N of M notes" from these.
        "is_stale": summary is not None and max_seq > summary["covers_through_seq"],
    }


# --- notes -----------------------------------------------------------------

def append_note(session_id: int, text: str) -> dict:
    """Append one note. `seq` is assigned inside the transaction so two
    concurrent appends can't collide (the UNIQUE(session_id, seq) index is the
    backstop if they somehow do)."""
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO notes (session_id, seq, text, created_at)
               VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM notes
                            WHERE session_id = ?), ?, ?)""",
            (session_id, session_id, text, now()),
        )
        row = conn.execute("SELECT * FROM notes WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


def session_text(
    session_id: int, after_seq: int = 0, through_seq: int | None = None
) -> tuple[str, int]:
    """Return (concatenated note text, highest seq included).

    Both bounds are exclusive-low / inclusive-high. `after_seq` gets the
    uncovered tail (incremental summarization); `through_seq` gets the already
    -summarized head, which is the byte-stable prefix we hand to prompt caching.
    """
    sql = "SELECT seq, text FROM notes WHERE session_id = ? AND seq > ?"
    params: list = [session_id, after_seq]
    if through_seq is not None:
        sql += " AND seq <= ?"
        params.append(through_seq)
    sql += " ORDER BY seq"

    with connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    if not rows:
        return "", after_seq
    return "\n\n".join(r["text"] for r in rows), rows[-1]["seq"]


# --- summaries -------------------------------------------------------------

def save_summary(
    session_id: int, covers_through_seq: int, body_text: str,
    body_json: str | None, model: str,
) -> dict:
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO summaries
                 (session_id, covers_through_seq, body_text, body_json, model, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (session_id, covers_through_seq, body_text, body_json, model, now()),
        )
        row = conn.execute(
            "SELECT * FROM summaries WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
    return dict(row)
