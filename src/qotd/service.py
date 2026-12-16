"""Publication and reconciliation with durable checkpoints around Discord calls."""

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from sqlite3 import Row
from typing import Protocol

from .catalog import PENDING, Catalog
from .rules import (
    MissingDiscord,
    RuleError,
    SendRejected,
    message_second,
    snowflake,
    utc,
    window_state,
)
from .store import Store


class Delivery(Protocol):
    """Send starters and manage their Discord threads for the service.

    A successful starter send returns the message ID. Raise ``SendRejected``
    only when the attempt definitely created no message. Other send failures
    leave the delivery waiting for operator review. Creating or finding a
    thread must be safe to retry using the saved starter ID.
    """

    async def send_starter(self, post: Row) -> str: ...
    async def ensure_thread(self, post: Row) -> str: ...
    async def verify_starter(self, post: Row, message: str) -> None: ...
    async def keep_thread_open(self, post: Row) -> None: ...
    async def snapshot_page(self, post: Row) -> list[dict]: ...


class Service:
    def __init__(
        self,
        store: Store,
        delivery: Delivery,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.db = store.db
        self.delivery = delivery
        self.clock = clock or (lambda: datetime.now(UTC))
        self.catalog = Catalog(store, self.clock)
        self._locks: dict[str, asyncio.Lock] = {}
        self._live_cursor: dict[str, int] = {}

    def _lock(self, guild: str) -> asyncio.Lock:
        return self._locks.setdefault(guild, asyncio.Lock())

    def post(self, guild: str, post_id: int) -> Row:
        row = self.db.execute(
            "SELECT * FROM posts WHERE guild=? AND id=?", (guild, post_id)
        ).fetchone()
        if row is None:
            raise RuleError("Publication not found.")
        return row

    def _slot_post(self, guild: str, slot: str | None) -> Row | None:
        return self.db.execute(
            "SELECT * FROM posts WHERE guild=? AND slot=?", (guild, slot)
        ).fetchone()

    def _pending_in_channel(self, guild: str, channel: str) -> Row | None:
        return self.db.execute(
            f"SELECT * FROM posts WHERE guild=? AND channel=? AND status IN {PENDING} "
            "ORDER BY id LIMIT 1",
            (guild, channel),
        ).fetchone()

    def queue(self, guild: str, key: str | None = None) -> tuple[str, datetime | None, Row | None]:
        deck = self.catalog.deck(guild, key)
        settings, schedule = self.catalog.settings(guild), self.catalog.schedule(guild)
        ready = self.catalog.next_ready(guild, deck["key"])
        if deck["key"] != settings["active_deck"]:
            return "inactive deck", None, ready
        if schedule is None:
            return "stopped", None, ready
        slot = schedule.slot(self.clock())
        if slot is None:
            return "waiting for start", schedule.first_due, ready
        existing = self._slot_post(guild, slot.isoformat()) or self._pending_in_channel(
            guild, deck["channel"]
        )
        if existing:
            status = {
                "queued": "recovering",
                "thread": "recovering",
                "sending": "needs review",
            }.get(existing["status"], "published")
        elif settings["suppressed_slot"] == slot.isoformat():
            status = "paused"
        else:
            status = "due" if ready else "empty"
        return status, slot, ready

    def pending(self, guild: str) -> list[Row]:
        return self.db.execute(
            f"SELECT * FROM posts WHERE guild=? AND status IN {PENDING} ORDER BY id", (guild,)
        ).fetchall()

    def _claim(self, guild: str) -> Row | None:
        self.catalog.ensure(guild)
        with self.store.write() as db:
            schedule = self.catalog.schedule(guild)
            if schedule is None:
                return None
            now = utc(self.clock())
            boundary = schedule.slot(now)
            if boundary is None:
                return None
            slot = boundary.isoformat()
            existing = self._slot_post(guild, slot)
            if existing is not None:
                return existing if existing["status"] in {"queued", "thread"} else None

            deck = self.catalog.deck(guild)
            if not deck["channel"] or self.catalog.settings(guild)["suppressed_slot"] == slot:
                return None
            pending = self._pending_in_channel(guild, deck["channel"])
            if pending is not None:
                # Finish the saved starter first. Uncertain sends need operator review.
                return None if pending["status"] == "sending" else pending
            question = self.catalog.next_ready(guild, deck["key"])
            if question is None:
                return None
            remaining = (
                db.execute(
                    """SELECT count(*) FROM questions
                   WHERE guild=? AND deck=? AND status IN ('ready','draft')""",
                    (guild, deck["key"]),
                ).fetchone()[0]
                - 1
            )
            result = db.execute(
                """INSERT INTO posts(guild,deck,deck_name,question,display_id,body,remaining,
                   channel,mode,slot,status,previous_at,archive_at)
                   VALUES (?,?,?,?,?,?,?,?,'scheduled',?,'queued',?,?)""",
                (
                    guild,
                    deck["key"],
                    deck["name"],
                    question["id"],
                    question["display_id"],
                    question["body"],
                    remaining,
                    deck["channel"],
                    slot,
                    (boundary + timedelta(hours=24)).isoformat(),
                    (boundary + timedelta(hours=48)).isoformat(),
                ),
            )
            db.execute("UPDATE questions SET status='reserved' WHERE id=?", (question["id"],))
            assert result.lastrowid is not None
            db.execute(
                """INSERT INTO publication_log(post_id,scheduled_at_s,cadence_seconds,claimed_at_s)
                   VALUES (?,?,?,?)""",
                (
                    result.lastrowid,
                    int(boundary.timestamp()),
                    schedule.cadence_seconds,
                    int(now.timestamp()),
                ),
            )
            return self.post(guild, result.lastrowid)

    async def publish(self, guild: str) -> Row | None:
        """Check the current recurring slot and return the post handled, if any.

        A pending delivery in the active channel can take priority over a new
        claim, so the returned post can belong to an earlier slot. Return
        ``None`` when there is no eligible delivery.
        """
        async with self._lock(guild):
            post = self._claim(guild)
            return None if post is None else await self._complete(post)

    async def _complete(self, post: Row) -> Row:
        guild, post_id = post["guild"], post["id"]
        if post["status"] == "queued":
            # Commit "sending" before calling Discord. If Discord accepts the
            # starter and we lose its ID, an operator must check before retrying.
            # Only a definite pre-send rejection puts it back in the queue automatically.
            with self.store.write() as db:
                claimed = db.execute(
                    "UPDATE posts SET status='sending' WHERE id=? AND status='queued'", (post_id,)
                ).rowcount
            if not claimed:
                return self.post(guild, post_id)
            try:
                message = snowflake(await self.delivery.send_starter(post))
            except SendRejected:
                with self.store.write() as db:
                    db.execute("UPDATE posts SET status='queued' WHERE id=?", (post_id,))
                raise RuleError(f"Discord rejected delivery #{post_id}; check channel permissions.")
            except (TimeoutError, OSError) as exc:
                raise RuleError(f"Delivery #{post_id} needs review before retrying.") from exc
            self._record_starter(post_id, message)
            post = self.post(guild, post_id)

        if post["status"] == "thread":
            thread = snowflake(await self.delivery.ensure_thread(post))
            now = utc(self.clock())
            with self.store.write() as db:
                finalized = db.execute(
                    "UPDATE posts SET status='current',thread=? WHERE id=? AND status='thread'",
                    (thread, post_id),
                ).rowcount
                if finalized:
                    db.execute(
                        "UPDATE questions SET status='used',used_at=? WHERE id=?",
                        (now.isoformat(), post["question"]),
                    )
        return self.post(guild, post_id)

    def _record_starter(self, post_id: int, message: str | None) -> None:
        with self.store.write() as db:
            changed = db.execute(
                "UPDATE posts SET status=?,message=? WHERE id=? AND status='sending'",
                ("thread" if message else "queued", message, post_id),
            ).rowcount
            if changed and message is not None:
                db.execute(
                    "UPDATE publication_log SET published_at_s=? WHERE post_id=?",
                    (message_second(message), post_id),
                )

    async def resolve(self, guild: str, post_id: int, message: str | None) -> Row:
        """Adopt a verified starter, or explicitly clear the uncertain-send hold."""
        async with self._lock(guild):
            post = self.post(guild, post_id)
            if post["status"] != "sending":
                raise RuleError("This delivery is not waiting for starter verification.")
            if message is not None:
                snowflake(message)
                if self.db.execute(
                    "SELECT 1 FROM posts WHERE guild=? AND message=?", (guild, message)
                ).fetchone():
                    raise RuleError("That starter is already assigned to a delivery.")
                await self.delivery.verify_starter(post, message)
            self._record_starter(post_id, message)
            return await self._complete(self.post(guild, post_id))

    async def discard_pending(self, guild: str, post_id: int) -> None:
        """Release a reservation after an operator has checked the Discord outcome."""
        async with self._lock(guild):
            with self.store.write() as db:
                post = self.post(guild, post_id)
                if post["status"] not in {"queued", "sending", "thread"}:
                    raise RuleError("Only pending deliveries can be discarded.")
                db.execute("DELETE FROM posts WHERE id=?", (post_id,))
                db.execute(
                    "UPDATE questions SET status='ready' WHERE id=? AND status='reserved'",
                    (post["question"],),
                )
                schedule = self.catalog.schedule(guild)
                slot = schedule.slot(self.clock()) if schedule else None
                if slot is not None and post["slot"] == slot.isoformat():
                    db.execute(
                        "UPDATE guilds SET suppressed_slot=? WHERE id=?", (post["slot"], guild)
                    )

    async def reconcile(
        self,
        guild: str,
        on_error: Callable[[int, Exception], None],
    ) -> None:
        # A short cadence can leave thousands of live threads. Check due
        # transitions first, then rotate through a small sample of steady posts.
        stamp = utc(self.clock()).isoformat()
        pending = self.db.execute(
            "SELECT id FROM posts WHERE guild=? AND status IN ('queued','thread') ORDER BY id",
            (guild,),
        ).fetchall()

        async def process(post_id: int) -> None:
            try:
                # Release between posts so an automatic slot can claim while
                # reconciliation is working through a backlog.
                async with self._lock(guild):
                    post = self.db.execute(
                        "SELECT * FROM posts WHERE guild=? AND id=?", (guild, post_id)
                    ).fetchone()
                    if post is None:
                        return
                    if post["status"] in {"queued", "thread"}:
                        await self._complete(post)
                    elif post["status"] in {"current", "previous", "archiving"}:
                        await self._reconcile_post(post)
            except Exception as exc:
                on_error(post_id, exc)

        for row in pending:
            await process(row["id"])
        due = self.db.execute(
            """SELECT id FROM posts WHERE guild=? AND (
                   status='archiving' OR (status='current' AND previous_at<=?)
                   OR (status='previous' AND archive_at<=?)
               ) ORDER BY archive_at,id LIMIT 60""",
            (guild, stamp, stamp),
        ).fetchall()

        for row in due:
            await process(row["id"])

        cursor = self._live_cursor.get(guild, 0)
        live = self.db.execute(
            """SELECT id FROM posts WHERE guild=? AND id>? AND (
                   (status='current' AND previous_at>?) OR (status='previous' AND archive_at>?)
               ) ORDER BY id LIMIT 15""",
            (guild, cursor, stamp, stamp),
        ).fetchall()
        processed = {row["id"] for row in due}
        for row in live:
            self._live_cursor[guild] = row["id"]
            if row["id"] not in processed:
                await process(row["id"])
        if len(live) < 15:
            self._live_cursor[guild] = 0

    async def _reconcile_post(self, post: Row) -> None:
        now = utc(self.clock())
        state = window_state(
            now,
            datetime.fromisoformat(post["previous_at"]),
            datetime.fromisoformat(post["archive_at"]),
        )
        if post["status"] == "archiving" or state == "archived":
            if post["status"] != "archiving":
                with self.store.write() as db:
                    db.execute(
                        "UPDATE posts SET status='archiving',archive_cutoff=? WHERE id=?",
                        (now.isoformat(), post["id"]),
                    )
                post = self.post(post["guild"], post["id"])
            try:
                batch = await self.delivery.snapshot_page(post)
                if batch:
                    with self.store.write() as db:
                        db.executemany(
                            "INSERT OR IGNORE INTO snapshots VALUES (?,?,?)",
                            ((post["id"], row["id"], json.dumps(row)) for row in batch),
                        )
                        db.execute(
                            "UPDATE posts SET archive_cursor=? WHERE id=?",
                            (batch[-1]["id"], post["id"]),
                        )
                    if len(batch) >= 100:
                        return
                await self.delivery.keep_thread_open(post)
            except MissingDiscord:
                state = "missing"
            else:
                state = "archived"
        else:
            try:
                await self.delivery.keep_thread_open(post)
            except MissingDiscord:
                state = "missing"
        if post["status"] != state:
            with self.store.write() as db:
                db.execute("UPDATE posts SET status=? WHERE id=?", (state, post["id"]))


def jump_url(post: Row) -> str:
    return f"https://discord.com/channels/{post['guild']}/{post['channel']}/{post['message']}"
