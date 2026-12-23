"""storage.py — Pure SQLite persistence layer for sessions.

This module owns the database connection and provides low-level CRUD
operations.  It holds NO in-memory session state — that lives in
session.py.  This separation keeps session lifecycle logic and
persistence decoupled.

Safety notes: every query is parameterized; the connection runs in WAL
mode with a busy timeout and is guarded by a lock (it is shared across
threads); the data directory/file are owner-only (rows contain project
paths and API-key fingerprints); a corrupt database file is quarantined
aside and recreated instead of crashing startup.
"""

import os
import sqlite3
import threading
import time
from pathlib import Path

from .utils import strip_control_chars

APP_DIR = Path.home() / ".climem"
DATABASE = APP_DIR / "sessions.db"

connection: sqlite3.Connection | None = None
_lock = threading.Lock()

_SCHEMA = """
    CREATE TABLE IF NOT EXISTS sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_name TEXT NOT NULL,
        working_directory TEXT NOT NULL,
        cli_tool TEXT NOT NULL,
        provider_name TEXT NOT NULL,
        model TEXT NOT NULL,
        api_key_fingerprint TEXT NOT NULL,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        ended_reason TEXT
    )
"""

_MAX_LIMIT = 1_000


def _chmod_private(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass  # e.g. filesystem without POSIX modes; not fatal


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(
        DATABASE, timeout=5.0, check_same_thread=False,
    )
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        # Detect a corrupt/non-database file now, not on first write.
        row = conn.execute("PRAGMA quick_check").fetchone()
        if not row or row[0] != "ok":
            raise sqlite3.DatabaseError(f"quick_check: {row!r}")
        conn.execute(_SCHEMA)
        conn.commit()
    except BaseException:
        conn.close()
        raise
    return conn


def _quarantine_corrupt() -> None:
    """Move a corrupt database (and WAL sidecars) aside, preserving it."""
    stamp = time.strftime("%Y%m%d_%H%M%S")
    for suffix in ("", "-wal", "-shm"):
        src = Path(str(DATABASE) + suffix)
        if src.exists():
            try:
                src.replace(Path(f"{DATABASE}.corrupt-{stamp}{suffix}"))
            except OSError:
                pass


def init_database() -> None:
    """Create the database directory and tables if they don't exist.

    Idempotent: re-initialising closes the previous connection instead
    of leaking it. A corrupt database is quarantined and recreated.
    """
    global connection

    with _lock:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass
            connection = None

        APP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        _chmod_private(APP_DIR, 0o700)

        try:
            connection = _connect()
        except sqlite3.DatabaseError:
            _quarantine_corrupt()
            connection = _connect()

        for suffix in ("", "-wal", "-shm"):
            _chmod_private(Path(str(DATABASE) + suffix), 0o600)

    print(f"✓ Database: {strip_control_chars(DATABASE)}")


def _text(value: object) -> str:
    """Coerce a NOT NULL column value; None becomes empty, never a crash."""
    return "" if value is None else str(value)


def insert_session(
    session_name: str,
    working_directory: str,
    cli_tool: str,
    provider_name: str,
    model: str,
    api_key_fingerprint: str,
    started_at: str,
) -> None:
    """Insert a new session row. No-op if the DB was never initialised."""
    with _lock:
        if connection is None:
            return
        with connection:
            connection.execute(
                """
                INSERT INTO sessions (
                    session_name, working_directory, cli_tool,
                    provider_name, model, api_key_fingerprint, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _text(session_name),
                    _text(working_directory),
                    _text(cli_tool),
                    _text(provider_name),
                    _text(model),
                    _text(api_key_fingerprint),
                    _text(started_at),
                ),
            )


def update_session_end(session_name: str, ended_at: str, ended_reason: str) -> None:
    """Record the end time and reason for a session.

    Only the newest still-open row with this name is touched, so a
    duplicated session_name can never rewrite an earlier session.
    """
    with _lock:
        if connection is None:
            return
        with connection:
            connection.execute(
                """
                UPDATE sessions
                SET ended_at = ?, ended_reason = ?
                WHERE id = (
                    SELECT MAX(id) FROM sessions
                    WHERE session_name = ? AND ended_at IS NULL
                )
                """,
                (_text(ended_at), _text(ended_reason), _text(session_name)),
            )


def close_database() -> None:
    """Close the database connection if open. Safe to call repeatedly."""
    global connection

    with _lock:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass
            connection = None


def get_recent_sessions(limit: int = 5) -> list[tuple]:
    """Return the most recent session rows, newest first."""
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 5
    # SQLite treats a negative LIMIT as "no limit" — clamp both ends.
    limit = max(0, min(limit, _MAX_LIMIT))

    with _lock:
        if connection is None:
            return []
        cursor = connection.execute(
            """
            SELECT session_name, working_directory, cli_tool,
                   provider_name, model, started_at, ended_at, ended_reason
            FROM sessions
            ORDER BY started_at DESC, id DESC
            LIMIT ?
            """,
            (limit,),
        )
        return cursor.fetchall()
