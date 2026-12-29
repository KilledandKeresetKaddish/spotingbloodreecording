"""SQLite access: one file, schema upgrades from app/migrations/*.sql."""

from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    # FastAPI may open a request's connection on one worker thread and use it on
    # another; each connection still serves a single request at a time.
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    """Apply every migration newer than the stored version. Returns the version reached.
    A migration is there whole, with its number, or not at all: one that stops halfway leaves
    nothing behind and runs again at the next start."""
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    current = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_version").fetchone()[0]
    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        version = int(sql_file.name.split("_", 1)[0])
        if version <= current:
            continue
        try:
            conn.executescript(f"BEGIN;\n{sql_file.read_text(encoding='utf-8')}\n"
                               f"INSERT INTO schema_version (version) VALUES ({version});\nCOMMIT;")
        except BaseException:
            conn.rollback()
            raise
        current = version
    if current >= 5:
        mend(conn)
    return current


def mend(conn: sqlite3.Connection) -> None:
    """Two branches were tried out before 0.4.0 with other forms of migration 005. A database
    that ran one says 5 and has no replaced_reminders, or one without remind_from."""
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(replaced_reminders)")}
    if not columns:
        conn.executescript((MIGRATIONS_DIR / "005_late_presses.sql").read_text(encoding="utf-8"))
    elif "remind_from" not in columns:
        conn.executescript("BEGIN; ALTER TABLE replaced_reminders ADD COLUMN remind_from TEXT;"
                           " DELETE FROM replaced_reminders; COMMIT;")  # what they kept does not say from when
