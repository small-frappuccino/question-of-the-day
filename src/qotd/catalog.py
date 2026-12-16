"""Guild settings and the ordered question catalog."""

import re
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta
from sqlite3 import Row

from .rules import (
    MAX_TIMER_SECONDS,
    RuleError,
    Schedule,
    check_cadence,
    parse_start_utc,
    question_input,
    snowflake,
    utc,
)
from .store import Store

DECK_KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}\Z")
PENDING = "('queued','sending','thread')"
IMMUTABLE = {"used", "reserved"}


class Catalog:
    def __init__(self, store: Store, clock: Callable[[], datetime]) -> None:
        self.store = store
        self.db = store.db
        self.clock = clock

    def ensure(self, guild: str) -> None:
        snowflake(guild)
        if self.db.execute("SELECT 1 FROM guilds WHERE id=?", (guild,)).fetchone():
            return
        with self.store.write() as db:
            db.execute("INSERT OR IGNORE INTO guilds(id) VALUES (?)", (guild,))
            db.execute(
                "INSERT OR IGNORE INTO decks(guild,key,name) VALUES (?, 'default', 'Default')",
                (guild,),
            )

    def settings(self, guild: str) -> Row:
        self.ensure(guild)
        return self.db.execute("SELECT * FROM guilds WHERE id=?", (guild,)).fetchone()

    def schedule(self, guild: str) -> Schedule | None:
        row = self.settings(guild)
        first = row["first_due_at"]
        return Schedule(datetime.fromisoformat(first), row["cadence_seconds"]) if first else None

    def deck(self, guild: str, key: str | None = None, *, allow_name: bool = False) -> Row:
        settings = self.settings(guild)
        row = self.db.execute(
            "SELECT * FROM decks WHERE guild=? AND key=?",
            (guild, settings["active_deck"] if key is None else key),
        ).fetchone()
        if row is not None:
            return row
        if allow_name and key is not None:
            name = key.strip().lower()
            matches = [deck for deck in self.decks(guild) if deck["name"].lower() == name]
            if len(matches) == 1:
                return matches[0]
            if matches:
                raise RuleError("More than one deck matches that name. Use the deck key.")
        raise RuleError("Deck not found.")

    def decks(self, guild: str) -> list[Row]:
        self.ensure(guild)
        return self.db.execute(
            "SELECT * FROM decks WHERE guild=? ORDER BY key", (guild,)
        ).fetchall()

    def set_cadence(self, guild: str, seconds: int) -> None:
        check_cadence(seconds)
        self.ensure(guild)
        with self.store.write() as db:
            settings = self.settings(guild)
            if settings["cadence_seconds"] == seconds:
                return
            if settings["first_due_at"]:
                raise RuleError("Stop the start timer or recurring posts before changing cadence.")
            db.execute("UPDATE guilds SET cadence_seconds=? WHERE id=?", (seconds, guild))

    def start(self, guild: str, at_utc: str | None = None) -> Schedule:
        requested = None if at_utc is None else parse_start_utc(at_utc)
        self.ensure(guild)
        with self.store.write() as db:
            settings = self.settings(guild)
            if settings["first_due_at"]:
                raise RuleError("A timer is already set. Stop it before starting a new one.")
            if not self.deck(guild)["channel"]:
                raise RuleError("Set the delivery channel before starting the timer.")
            cadence = settings["cadence_seconds"]
            now = utc(self.clock())
            if requested is not None and not (
                now.replace(microsecond=0)
                <= requested
                <= now + timedelta(seconds=MAX_TIMER_SECONDS)
            ):
                raise RuleError("Choose a UTC start time from now through the next 365 days.")
            first_due = requested if requested is not None else now + timedelta(seconds=cadence)
            schedule = Schedule(first_due, cadence)
            db.execute(
                "UPDATE guilds SET first_due_at=?,suppressed_slot=NULL WHERE id=?",
                (schedule.first_due.isoformat(), guild),
            )
        return schedule

    def stop(self, guild: str) -> None:
        self.ensure(guild)
        with self.store.write() as db:
            db.execute(
                "UPDATE guilds SET first_due_at=NULL,suppressed_slot=NULL WHERE id=?", (guild,)
            )

    def put_deck(self, guild: str, key: str, name: str, channel: str | None = None) -> None:
        self.ensure(guild)
        name = name.strip()
        if not DECK_KEY.fullmatch(key) or not 1 <= len(name) <= 80:
            raise RuleError("Use a lowercase deck key (1–32 characters) and a name (1–80).")
        if channel is not None:
            snowflake(channel)
        with self.store.write() as db:
            if any(
                deck["key"] != key and deck["name"].lower() == name.lower()
                for deck in self.decks(guild)
            ):
                raise RuleError("Deck names must be unique in this server.")
            db.execute(
                """INSERT INTO decks(guild,key,name,channel) VALUES (?,?,?,?)
                   ON CONFLICT(guild,key) DO UPDATE SET name=excluded.name,
                   channel=coalesce(excluded.channel,decks.channel)""",
                (guild, key, name, channel),
            )

    def set_channel(self, guild: str, channel: str) -> None:
        deck = self.deck(guild)
        self.put_deck(guild, deck["key"], deck["name"], channel)

    def activate(self, guild: str, key: str) -> None:
        self.ensure(guild)
        with self.store.write() as db:
            self.deck(guild, key)
            settings = self.settings(guild)
            if key == settings["active_deck"]:
                return
            if settings["first_due_at"]:
                raise RuleError("Stop the start timer or recurring posts before changing decks.")
            db.execute("UPDATE guilds SET active_deck=? WHERE id=?", (key, guild))

    def remove_deck(self, guild: str, key: str) -> None:
        self.ensure(guild)
        with self.store.write() as db:
            self.deck(guild, key)
            if key == self.settings(guild)["active_deck"]:
                raise RuleError("Activate a different deck first.")
            self._require_no_pending(guild, key)
            db.execute("DELETE FROM questions WHERE guild=? AND deck=?", (guild, key))
            db.execute("DELETE FROM decks WHERE guild=? AND key=?", (guild, key))

    def roles(self, guild: str) -> set[str]:
        self.ensure(guild)
        return {r[0] for r in self.db.execute("SELECT role FROM roles WHERE guild=?", (guild,))}

    def set_role(self, guild: str, role: str, grant: bool) -> None:
        self.ensure(guild)
        snowflake(role)
        with self.store.write() as db:
            if grant:
                db.execute("INSERT OR IGNORE INTO roles VALUES (?,?)", (guild, role))
            else:
                db.execute("DELETE FROM roles WHERE guild=? AND role=?", (guild, role))

    def questions(self, guild: str, key: str | None = None) -> list[Row]:
        deck = self.deck(guild, key)
        return self.db.execute(
            """SELECT *, row_number() OVER (ORDER BY position,id) AS display_id
               FROM questions WHERE guild=? AND deck=? ORDER BY position,id""",
            (guild, deck["key"]),
        ).fetchall()

    def next_ready(self, guild: str, key: str) -> Row | None:
        return self.db.execute(
            """SELECT q.*, (
                   SELECT count(*) FROM questions
                   WHERE guild=q.guild AND deck=q.deck AND (position,id)<=(q.position,q.id)
               ) AS display_id FROM questions q
               WHERE guild=? AND deck=? AND status='ready' ORDER BY position,id LIMIT 1""",
            (guild, key),
        ).fetchone()

    def question_page(self, guild: str, key: str, offset: int, limit: int) -> list[Row]:
        return self.db.execute(
            """SELECT *, row_number() OVER (ORDER BY position,id) AS display_id
               FROM questions WHERE guild=? AND deck=? ORDER BY position,id LIMIT ? OFFSET ?""",
            (guild, key, limit, offset),
        ).fetchall()

    def add(
        self, guild: str, actor: str, body: str, key: str | None = None, status: str = "ready"
    ) -> Row:
        body, status = question_input(body, status)
        self.ensure(guild)
        with self.store.write():
            deck = self.deck(guild, key)["key"]
            item = self._insert(guild, deck, actor, body, status)
            return self.db.execute(
                """SELECT *, (SELECT count(*) FROM questions WHERE guild=? AND deck=?)
                   AS display_id FROM questions WHERE id=?""",
                (guild, deck, item),
            ).fetchone()

    def add_batch(self, guild: str, actor: str, key: str, bodies: Iterable[str]) -> int:
        validated = []
        for index, body in enumerate(bodies, start=1):
            try:
                validated.append(question_input(body)[0])
            except RuleError as exc:
                raise RuleError(f"Question #{index}: {exc}") from exc
            except UnicodeEncodeError as exc:
                raise RuleError(f"Question #{index} contains invalid Unicode.") from exc
        if not validated:
            raise RuleError("Provide at least one question.")
        self.ensure(guild)
        with self.store.write():
            self.deck(guild, key)
            for body in validated:
                self._insert(guild, key, actor, body, "ready")
        return len(validated)

    def _insert(
        self, guild: str, key: str, actor: str, body: str, status: str, used_at: str | None = None
    ) -> int:
        cursor = self.db.execute(
            """INSERT INTO questions(guild,deck,position,body,status,actor,used_at)
               SELECT ?,?,coalesce(max(position),0)+1,?,?,?,?
               FROM questions WHERE guild=? AND deck=?""",
            (guild, key, body, status, actor, used_at, guild, key),
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    @staticmethod
    def visible(rows: Sequence[Row], display_id: int) -> Row:
        if type(display_id) is not int or not 1 <= display_id <= len(rows):
            raise RuleError("Question ID not found in this deck.")
        return rows[display_id - 1]

    def _order(self, ids: Iterable[int]) -> None:
        self.db.executemany("UPDATE questions SET position=? WHERE id=?", enumerate(ids, start=1))

    def reorder(self, guild: str, key: str, display_ids: list[int]) -> None:
        """Move questions to the front using their current one-based display IDs.

        Listed questions follow the supplied order. The rest keep their
        relative order.
        """
        if not display_ids or len(set(display_ids)) != len(display_ids):
            raise RuleError("Provide distinct question IDs in the desired order.")
        self.ensure(guild)
        with self.store.write():
            rows = self.questions(guild, key)
            ids = [self.visible(rows, n)["id"] for n in display_ids]
            seen = set(ids)
            self._order(ids + [row["id"] for row in rows if row["id"] not in seen])

    def edit(self, guild: str, key: str, display_id: int, body: str, status: str) -> None:
        body, status = question_input(body, status)
        self.change(guild, key, display_id, "edit", body, status)

    def change(
        self,
        guild: str,
        key: str,
        display_id: int,
        action: str,
        body: str | None = None,
        status: str | None = None,
    ) -> int:
        self.ensure(guild)
        with self.store.write() as db:
            rows = self.questions(guild, key)
            item = self.visible(rows, display_id)
            item_id = item["id"]
            if action == "recover":
                if item["status"] != "used":
                    raise RuleError("Only used questions can be recovered.")
                db.execute(
                    "UPDATE questions SET status='ready',used_at=NULL WHERE id=?", (item_id,)
                )
            elif item["status"] in IMMUTABLE:
                raise RuleError("Used and reserved questions cannot be changed.")
            if action == "remove":
                db.execute("DELETE FROM questions WHERE id=?", (item_id,))
                return display_id
            if action == "edit":
                db.execute(
                    "UPDATE questions SET body=?,status=? WHERE id=?", (body, status, item_id)
                )
                return display_id
            if action not in {"next", "recover"}:
                raise ValueError("Unknown question action")
            if action == "next" and item["status"] != "ready":
                raise RuleError("Only ready questions can be moved to the next slot.")
            first = next(
                (i for i, row in enumerate(rows) if row["status"] not in IMMUTABLE), len(rows)
            )
            target = first if action == "next" else min(first, display_id - 1)
            order = [row["id"] for row in rows if row["id"] != item_id]
            order.insert(target, item_id)
            self._order(order)
            return target + 1

    def _require_no_pending(self, guild: str, key: str) -> None:
        if self.db.execute(
            f"SELECT 1 FROM posts WHERE guild=? AND deck=? AND status IN {PENDING}", (guild, key)
        ).fetchone():
            raise RuleError("Resolve the pending delivery before changing this deck.")

    def reset(self, guild: str, key: str) -> tuple[int, int, bool]:
        self.ensure(guild)
        with self.store.write() as db:
            self.deck(guild, key)
            self._require_no_pending(guild, key)
            schedule = self.schedule(guild)
            active_slot = schedule.slot(self.clock()) if schedule else None
            suppress = False
            # Remember if this slot already posted before deleting its history.
            # Otherwise the scheduler could see an empty slot and post again.
            if active_slot is not None and key == self.settings(guild)["active_deck"]:
                slot = active_slot.isoformat()
                suppress = (
                    db.execute(
                        "SELECT 1 FROM posts WHERE guild=? AND deck=? AND slot=? AND message IS NOT NULL",
                        (guild, key, slot),
                    ).fetchone()
                    is not None
                )
                if suppress:
                    db.execute("UPDATE guilds SET suppressed_slot=? WHERE id=?", (slot, guild))
            changed = db.execute(
                """UPDATE questions SET status='ready',used_at=NULL
                   WHERE guild=? AND deck=? AND status='used'""",
                (guild, key),
            ).rowcount
            removed = db.execute(
                "DELETE FROM posts WHERE guild=? AND deck=?", (guild, key)
            ).rowcount
            return changed, removed, suppress
