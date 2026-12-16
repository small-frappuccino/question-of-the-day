"""Historical embed collection, backup and deck import."""

import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from .catalog import IMMUTABLE, Catalog
from .rules import question_input, utc

DEFAULT_TITLES = ("question of the day", "question!!")
HISTORY_SCAN_LIMIT = 5000


@dataclass(frozen=True)
class HistoryMessage:
    id: str
    author: str
    created_at: datetime
    embeds: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Collected:
    message: str
    channel: str
    author: str
    created_at: str
    title: str
    body: str


def comparison(body: str) -> str:
    return " ".join(body.split()).lower()


def extract(
    message: HistoryMessage,
    channel: str,
    authors: set[str],
    start: date | None = None,
    patterns: tuple[str, ...] = DEFAULT_TITLES,
) -> Collected | None:
    created = utc(message.created_at)
    if (authors and message.author not in authors) or (start and created.date() < start):
        return None
    for title, description in message.embeds:
        if not any(
            pattern.strip().lower() in title.lower() for pattern in patterns if pattern.strip()
        ):
            continue
        for line in description.splitlines():
            body = " ".join(line.split())
            if body:
                return Collected(
                    message.id, channel, message.author, created.isoformat(), title, body
                )
    return None


def render_history(records: Iterable[Collected]) -> str:
    return "".join(f"{record.body}\n" for record in records)


class History:
    def __init__(self, catalog: Catalog, backup_dir: Path) -> None:
        self.catalog = catalog
        self.db = catalog.db
        self.store = catalog.store
        self.backup_dir = backup_dir

    def records(self, guild: str) -> list[Collected]:
        return [
            Collected(*row)
            for row in self.db.execute(
                """SELECT message,channel,author,created_at,title,body FROM collected
                   WHERE guild=? ORDER BY created_at,length(message),message""",
                (guild,),
            )
        ]

    def save(self, guild: str, records: Iterable[Collected]) -> int:
        self.catalog.ensure(guild)
        with self.store.write() as db:
            return db.executemany(
                "INSERT OR IGNORE INTO collected VALUES (?,?,?,?,?,?,?)",
                (
                    (guild, r.message, r.channel, r.author, r.created_at, r.title, r.body)
                    for r in records
                ),
            ).rowcount

    def _remove_matches(self, guild: str, deck: str, keys: set[str]) -> tuple[set[str], int, int]:
        immutable = set()
        duplicate_count = deleted_count = 0
        for question in self.catalog.questions(guild, deck):
            key = comparison(question["body"])
            if key not in keys:
                continue
            duplicate_count += 1
            if question["status"] in IMMUTABLE:
                immutable.add(key)
            else:
                self.db.execute("DELETE FROM questions WHERE id=?", (question["id"],))
                deleted_count += 1
        return immutable, duplicate_count, deleted_count

    def dedup(self, guild: str, deck: str) -> tuple[int, int]:
        self.catalog.ensure(guild)
        with self.store.write():
            _, duplicates, deleted = self._remove_matches(
                guild, deck, {comparison(record.body) for record in self.records(guild)}
            )
        return duplicates, deleted

    def import_into(
        self,
        guild: str,
        deck: str,
        actor: str,
        records: list[Collected],
    ) -> tuple[int, int, int, int, Path | None]:
        """Import collected prompts as used questions after backing up their text.

        Return the counts of newly stored source messages, inserted used
        questions, matching deck entries (including used and reserved entries),
        and deleted mutable entries, followed by the backup path. Empty input
        returns four zeros and no path.
        """
        self.catalog.deck(guild, deck)
        if not records:
            return 0, 0, 0, 0, None
        records = sorted(records, key=lambda r: (r.created_at, int(r.message)))
        # Save the collected history first so it is available if the backup fails.
        # Change the deck only after writing the text backup. If the deck update
        # fails, both the collected history and the backup remain available.
        new = self.save(guild, records)
        self.backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        backup_path = None
        try:
            with NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix=f"qotd-import-{guild}-{deck}-",
                suffix=".txt",
                dir=self.backup_dir,
                delete=False,
            ) as backup:
                backup_path = Path(backup.name)
                backup.write(render_history(records))
                backup.flush()
                os.fsync(backup.fileno())
        except OSError:
            if backup_path is not None:
                backup_path.unlink(missing_ok=True)
            raise

        unique = {}
        for record in records:
            unique.setdefault(comparison(record.body), record)
        with self.store.write():
            immutable, duplicates, deleted = self._remove_matches(guild, deck, set(unique))
            rows = self.catalog.questions(guild, deck)
            first_mutable = next(
                (index for index, row in enumerate(rows) if row["status"] not in IMMUTABLE),
                len(rows),
            )
            ids = [
                self.catalog._insert(
                    guild,
                    deck,
                    actor,
                    question_input(record.body)[0],
                    "used",
                    record.created_at,
                )
                for key, record in unique.items()
                if key not in immutable
            ]
            order = [row["id"] for row in rows]
            order[first_mutable:first_mutable] = ids
            self.catalog._order(order)
        return new, len(ids), duplicates, deleted, backup_path
