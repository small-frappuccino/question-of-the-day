"""SQLite state for a standalone instance; never hold a transaction across Discord I/O."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .rules import message_second

CADENCE_COLUMN = (
    "cadence_seconds INTEGER NOT NULL DEFAULT 86400 "
    "CHECK (typeof(cadence_seconds)='integer' AND cadence_seconds BETWEEN 1 AND 31536000)"
)

PUBLICATION_LOG_COLUMNS = """(
    post_id INTEGER PRIMARY KEY REFERENCES posts(id) ON DELETE CASCADE,
    scheduled_at_s INTEGER,
    cadence_seconds INTEGER,
    claimed_at_s INTEGER,
    published_at_s INTEGER
)
"""

SCHEMA = f"""
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS guilds (
    id TEXT PRIMARY KEY,
    {CADENCE_COLUMN},
    first_due_at TEXT,
    active_deck TEXT NOT NULL DEFAULT 'default',
    suppressed_slot TEXT
);
CREATE TABLE IF NOT EXISTS roles (
    guild TEXT NOT NULL REFERENCES guilds(id),
    role TEXT NOT NULL,
    PRIMARY KEY (guild, role)
);
CREATE TABLE IF NOT EXISTS decks (
    guild TEXT NOT NULL REFERENCES guilds(id),
    key TEXT NOT NULL,
    name TEXT NOT NULL,
    channel TEXT,
    PRIMARY KEY (guild, key)
);
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild TEXT NOT NULL,
    deck TEXT NOT NULL,
    position INTEGER NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft','ready','disabled','reserved','used')),
    actor TEXT NOT NULL,
    used_at TEXT,
    FOREIGN KEY (guild, deck) REFERENCES decks(guild, key)
);
CREATE INDEX IF NOT EXISTS question_order ON questions(guild, deck, position, id);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild TEXT NOT NULL REFERENCES guilds(id),
    deck TEXT NOT NULL,
    deck_name TEXT NOT NULL,
    question INTEGER NOT NULL,
    display_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    remaining INTEGER NOT NULL,
    channel TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('scheduled','manual','outside')),
    slot TEXT,
    status TEXT NOT NULL CHECK (status IN (
        'queued','sending','thread','current','previous','archiving','archived','missing'
    )),
    previous_at TEXT NOT NULL,
    archive_at TEXT NOT NULL,
    message TEXT,
    thread TEXT,
    archive_cursor TEXT,
    archive_cutoff TEXT,
    UNIQUE (guild, slot),
    UNIQUE (guild, message)
);
CREATE INDEX IF NOT EXISTS post_lifecycle ON posts(guild, status, id);
CREATE TABLE IF NOT EXISTS snapshots (
    post INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    message TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (post, message)
);
CREATE TABLE IF NOT EXISTS collected (
    guild TEXT NOT NULL REFERENCES guilds(id),
    message TEXT NOT NULL,
    channel TEXT NOT NULL,
    author TEXT NOT NULL,
    created_at TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (guild, message)
);
CREATE TABLE IF NOT EXISTS publication_log {PUBLICATION_LOG_COLUMNS};
PRAGMA user_version = 4;
COMMIT;
"""


class Store:
    def __init__(self, path: Path | str, *, upgrade: bool = False) -> None:
        self.db = sqlite3.connect(path, isolation_level=None, timeout=2)
        self.db.row_factory = sqlite3.Row
        try:
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version not in {0, 1, 2, 3, 4}:
                raise RuntimeError(f"Unsupported QOTD database version: {version}")
            if version == 0 and upgrade:
                raise RuntimeError("No existing QOTD schema to upgrade.")
            if (
                version == 0
                and self.db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
                ).fetchone()
            ):
                raise RuntimeError(
                    "Refusing to initialize QOTD in an existing unversioned database"
                )
            if (
                version in {1, 2, 3, 4}
                and not self.db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='posts'"
                ).fetchone()
            ):
                raise RuntimeError("Database is not a QOTD database")
            if version in {1, 2, 3} and not upgrade:
                raise RuntimeError(
                    "Database uses an older schedule format. Stop the bot, back up the data, "
                    "and run qotd --upgrade-database."
                )
            self.db.execute("PRAGMA foreign_keys = ON")
            self.db.execute("PRAGMA journal_mode = WAL")
            self.db.execute("PRAGMA synchronous = FULL")
            if version == 0:
                self.db.executescript(SCHEMA)
            elif version in {1, 2, 3}:
                with self.write() as db:
                    # Check again under the writer lock in case another upgrader finished.
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    if version == 4:
                        return
                    if version in {1, 2}:
                        db.execute(f"ALTER TABLE guilds ADD COLUMN {CADENCE_COLUMN}")
                    if version == 1:
                        db.execute("ALTER TABLE guilds ADD COLUMN first_due_at TEXT")
                        db.execute("UPDATE guilds SET suppressed_slot=NULL")
                    elif version == 2:
                        db.execute("UPDATE guilds SET cadence_seconds=cadence_minutes * 60")
                        db.execute("ALTER TABLE guilds DROP COLUMN cadence_minutes")
                    db.execute(f"CREATE TABLE publication_log {PUBLICATION_LOG_COLUMNS}")
                    self._backfill_publication_log(db)
                    db.execute("PRAGMA user_version = 4")
        except BaseException:
            self.db.close()
            raise

    @staticmethod
    def _backfill_publication_log(db: sqlite3.Connection) -> None:
        # Old daily slot keys contain only a date. No historical claim time
        # or per-publication cadence was recorded by any earlier schema.
        posts = db.execute("SELECT id,slot,message FROM posts WHERE mode='scheduled'")

        def entries():
            for post_id, slot, message in posts:
                due = datetime.fromisoformat(slot) if slot else None
                scheduled = int(due.timestamp()) if due and due.utcoffset() is not None else None
                published = message_second(message) if message is not None else None
                yield post_id, scheduled, published

        db.executemany(
            "INSERT INTO publication_log(post_id,scheduled_at_s,published_at_s) VALUES (?,?,?)",
            entries(),
        )

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """Start an immediate transaction and yield the store's connection.

        Commit on normal exit and roll back if the block raises. Use one
        write block per connection at a time and keep it synchronous.
        """
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
