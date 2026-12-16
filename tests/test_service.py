import asyncio
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

from qotd.rules import MissingDiscord, RuleError, SendRejected
from qotd.service import Service, jump_url
from qotd.store import Store


class DiscordFake:
    def __init__(self):
        self.sends = []
        self.starts = []
        self.opened = []
        self.cursors = []
        self.pages = []
        self.verified = []
        self.send_error = None
        self.thread_error = None
        self.open_error = None
        self.entered = asyncio.Event()
        self.release = None

    async def send_starter(self, post):
        if self.send_error:
            raise self.send_error
        message = str(100 + len(self.sends))
        self.sends.append((post["id"], post["channel"], post["body"], message))
        self.entered.set()
        if self.release is not None:
            await self.release.wait()
        return message

    async def ensure_thread(self, post):
        self.starts.append((post["id"], post["message"]))
        if self.thread_error:
            raise self.thread_error
        return post["message"]

    async def verify_starter(self, post, message):
        if (post["id"], post["channel"], post["body"], message) not in self.sends:
            raise RuleError("Not the expected starter.")
        self.verified.append(message)

    async def keep_thread_open(self, post):
        self.opened.append(post["thread"])
        if self.open_error:
            raise self.open_error

    async def snapshot_page(self, post):
        self.cursors.append((post["archive_cursor"], post["archive_cutoff"]))
        item = self.pages.pop(0) if self.pages else []
        if isinstance(item, Exception):
            raise item
        return item


class PublicationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.sqlite3"
        self.discord = DiscordFake()
        self.now = datetime(2026, 11, 10, 17, 45, tzinfo=UTC)
        self.service = self.new_service()
        self.configure("1")

    def new_service(self):
        store = Store(self.path)
        self.addCleanup(store.close)
        return Service(store, self.discord, lambda: self.now)

    def configure(self, guild):
        cat = self.service.catalog
        cat.set_channel(guild, "31")
        cat.start(guild, self.now.isoformat())

    def add(self, body, status="ready", guild="1"):
        return self.service.catalog.add(guild, "7", body, status=status)

    def states(self, guild="1"):
        return [q["status"] for q in self.service.catalog.questions(guild)]

    async def reconcile(self, service=None, guild="1"):
        errors = []
        await (service or self.service).reconcile(
            guild, lambda post, exc: errors.append((post, exc))
        )
        return errors

    async def test_start_delay_survives_restart_and_fires_on_exact_boundary(self):
        self.add("First")
        cat = self.service.catalog
        cat.stop("1")
        first = cat.start("1", "2026-11-10 17:45:07").first_due
        self.assertEqual(self.service.queue("1")[:2], ("waiting for start", first))
        restarted = self.new_service()
        self.now = first - timedelta(microseconds=1)
        self.assertIsNone(await restarted.publish("1"))
        self.assertEqual(self.discord.sends, [])
        self.now = first
        post = await restarted.publish("1")
        self.assertEqual(post["slot"], "2026-11-10T17:45:07+00:00")
        self.assertEqual(post["previous_at"], "2026-11-11T17:45:07+00:00")
        self.assertEqual(post["archive_at"], "2026-11-12T17:45:07+00:00")
        self.assertEqual(jump_url(post), "https://discord.com/channels/1/31/100")
        self.assertIsNone(await self.new_service().publish("1"))

    async def test_one_hour_offline_preserves_daily_utc_anchor_and_logs_actual_seconds(self):
        cat = self.service.catalog
        cat.stop("1")
        cat.set_cadence("1", 86400)
        cat.start("1", "2026-11-11 18:30:15")
        self.add("First")
        self.add("Second")
        # Discord message IDs encode 19:30:17 UTC and next day's 18:30:15 UTC.
        send = AsyncMock(side_effect=["1570158745747456001", "1570506025730048001"])
        self.discord.send_starter = send
        self.now = datetime(2026, 11, 11, 18, 30, 14, tzinfo=UTC)
        self.assertIsNone(await self.service.publish("1"))
        self.now = datetime(2026, 11, 11, 19, 30, 15, tzinfo=UTC)
        restarted = self.new_service()
        await restarted.publish("1")
        self.assertIsNone(await self.new_service().publish("1"))
        self.now = datetime(2026, 11, 12, 18, 30, 14, tzinfo=UTC)
        self.assertIsNone(await restarted.publish("1"))
        self.now += timedelta(seconds=1)
        await restarted.publish("1")
        self.assertEqual(send.await_count, 2)
        self.assertEqual(
            [
                tuple(row)
                for row in restarted.db.execute(
                    "SELECT scheduled_at_s,cadence_seconds,claimed_at_s,published_at_s "
                    "FROM publication_log ORDER BY post_id"
                )
            ],
            [
                (1794421815, 86400, 1794425415, 1794425417),
                (1794508215, 86400, 1794508215, 1794508215),
            ],
        )

    async def test_minute_cadence_publishes_once_per_slot_on_the_same_day(self):
        for body in ("First", "Second", "Third"):
            self.add(body)
        cat = self.service.catalog
        cat.stop("1")
        cat.set_cadence("1", 60)
        start = cat.start("1").first_due
        self.now = start + timedelta(seconds=15)
        first = await self.service.publish("1")
        self.assertEqual(first["slot"], start.isoformat())
        self.assertEqual(first["body"], "First")
        self.assertEqual(first["archive_at"], "2026-11-12T17:46:00+00:00")
        self.now = start + timedelta(seconds=59)
        self.assertIsNone(await self.service.publish("1"))
        self.now = start + timedelta(minutes=1)
        second = await self.service.publish("1")
        self.assertEqual(second["slot"], "2026-11-10T17:47:00+00:00")
        self.assertEqual(second["body"], "Second")
        self.assertEqual(self.service.queue("1")[:2], ("published", self.now))
        self.assertEqual(self.service.queue("1")[2]["body"], "Third")
        self.assertEqual(self.states(), ["used", "used", "ready"])

    async def test_restart_detects_one_unfilled_current_slot_without_replaying_downtime(self):
        self.add("First")
        self.add("Second")
        self.now += timedelta(days=4, minutes=3)
        restarted = self.new_service()
        post = await restarted.publish("1")
        self.assertEqual(post["slot"], "2026-11-14T17:45:00+00:00")
        self.assertIsNone(await restarted.publish("1"))
        self.assertEqual(self.states(), ["used", "ready"])
        self.assertEqual(len(self.discord.sends), 1)

    async def test_three_forty_second_slots_have_three_starters_and_three_matching_threads(self):
        cat = self.service.catalog
        cat.stop("1")
        cat.set_cadence("1", 40)
        first = cat.start("1").first_due
        self.assertEqual(first, self.now + timedelta(seconds=40))
        for question in ("A", "B", "C"):
            self.add(question)
        for elapsed in (0, 40, 80):
            self.now = first + timedelta(seconds=elapsed) - timedelta(microseconds=1)
            self.assertIsNone(await self.service.publish("1"))
            self.now += timedelta(microseconds=1)
            post = await self.service.publish("1")
            self.assertEqual((post["slot"], post["status"]), (self.now.isoformat(), "current"))
            self.assertEqual(post["thread"], post["message"])
            self.service = self.new_service()
            self.assertIsNone(await self.service.publish("1"))
        self.assertEqual(
            [row[2:] for row in self.discord.sends], [("A", "100"), ("B", "101"), ("C", "102")]
        )
        self.assertEqual([message for _, message in self.discord.starts], ["100", "101", "102"])
        self.assertEqual(self.states(), ["used"] * 3)

    async def test_previous_post_does_not_block_today(self):
        self.add("A")
        self.add("B")
        old = await self.service.publish("1")
        self.now += timedelta(days=1)
        new = await self.service.publish("1")
        self.assertNotEqual(old["slot"], new["slot"])
        self.assertEqual(await self.reconcile(), [])
        self.assertEqual(self.service.post("1", old["id"])["status"], "previous")
        self.assertEqual(self.service.post("1", new["id"])["status"], "current")

    async def test_stopping_cancels_waiting_and_running_timers(self):
        self.add("One")
        cat = self.service.catalog
        cat.stop("1")
        cat.start("1", "2026-11-10 17:45:05")
        cat.stop("1")
        self.now += timedelta(days=1)
        self.assertIsNone(await self.new_service().publish("1"))
        first = cat.start("1").first_due
        self.now = first
        self.add("Two")
        self.assertEqual((await self.service.publish("1"))["body"], "One")
        cat.stop("1")
        self.now += timedelta(days=1)
        self.assertIsNone(await self.service.publish("1"))
        self.assertEqual(len(self.discord.sends), 1)
        self.assertEqual(self.service.queue("1")[:2], ("stopped", None))
        self.assertEqual(self.states(), ["used", "ready"])

    async def test_queue_order_skips_draft_disabled_and_used(self):
        self.add("Draft", "draft")
        self.add("First")
        self.add("Disabled", "disabled")
        self.add("Second")
        self.service.catalog.reorder("1", "default", [4, 3])
        post = await self.service.publish("1")
        self.assertEqual((post["body"], post["display_id"], post["remaining"]), ("Second", 1, 2))
        self.now += timedelta(days=1)
        next_post = await self.service.publish("1")
        self.assertEqual(next_post["body"], "First")
        self.now += timedelta(days=1)
        self.assertIsNone(await self.service.publish("1"))
        self.assertEqual(self.states(), ["used", "disabled", "draft", "used"])

    async def test_empty_scheduled_cycle_does_not_claim_slot(self):
        self.now += timedelta(days=1)
        self.assertIsNone(await self.service.publish("1"))
        self.assertEqual(self.service.queue("1")[0], "empty")
        self.add("Later")
        self.assertEqual((await self.service.publish("1"))["body"], "Later")

    async def test_reset_preserves_order_pauses_current_slot_and_does_not_touch_discord(self):
        self.add("Draft", "draft")
        self.add("First")
        self.add("Second")
        post = await self.service.publish("1")
        self.assertEqual(self.service.catalog.reset("1", "default"), (1, 1, True))
        self.assertEqual(self.states(), ["draft", "ready", "ready"])
        self.assertEqual(self.service.queue("1")[0], "paused")
        self.assertIsNone(await self.service.publish("1"))
        self.assertEqual(len(self.discord.sends), 1)
        self.now += timedelta(days=1)
        self.assertEqual((await self.service.publish("1"))["question"], post["question"])

    async def test_reset_of_inactive_deck_preserves_active_history(self):
        self.add("Active")
        official = await self.service.publish("1")
        self.service.catalog.put_deck("1", "other", "Other")
        self.assertEqual(self.service.catalog.reset("1", "other"), (0, 0, False))
        self.assertEqual(self.service.post("1", official["id"])["message"], "100")

    async def test_two_connection_slot_conflict_while_discord_send_is_waiting(self):
        self.add("First")
        self.add("Second")
        peer = self.new_service()
        self.discord.release = asyncio.Event()
        running = asyncio.create_task(self.service.publish("1"))
        try:
            await asyncio.wait_for(self.discord.entered.wait(), 1)
            self.assertIsNone(await peer.publish("1"))
            with self.assertRaisesRegex(RuleError, "pending delivery"):
                peer.catalog.reset("1", "default")
            self.assertEqual(self.states(), ["reserved", "ready"])
        finally:
            self.discord.release.set()
            await running
        self.assertEqual(len(self.discord.sends), 1)
        self.assertEqual(self.states(), ["used", "ready"])

    async def test_thread_failure_is_recoverable_after_reopening_database(self):
        self.add("First")
        self.discord.thread_error = OSError("network")
        with self.assertRaises(OSError):
            await self.service.publish("1")
        (pending,) = self.service.pending("1")
        self.assertEqual((pending["status"], pending["message"]), ("thread", "100"))
        self.assertEqual(self.states(), ["reserved"])
        self.discord.thread_error = None
        restarted = self.new_service()
        self.assertEqual(await self.reconcile(restarted), [])
        self.assertEqual(len(self.discord.sends), 1)
        self.assertEqual(self.discord.starts, [(pending["id"], "100")] * 2)
        self.assertEqual(self.states(), ["used"])

    async def test_definite_rejection_can_retry_without_new_reservation(self):
        original = self.add("First")
        self.discord.send_error = SendRejected()
        with self.assertRaisesRegex(RuleError, "Discord rejected"):
            await self.service.publish("1")
        (pending,) = self.service.pending("1")
        self.assertEqual(pending["status"], "queued")
        self.discord.send_error = None
        self.assertEqual(await self.reconcile(self.new_service()), [])
        self.assertEqual(self.service.post("1", pending["id"])["question"], original["id"])
        self.assertEqual(len(self.discord.sends), 1)

    async def test_cancellation_during_send_holds_delivery_across_restart(self):
        self.add("Question")
        self.discord.release = asyncio.Event()
        job = asyncio.create_task(self.service.publish("1"))
        try:
            await asyncio.wait_for(self.discord.entered.wait(), 1)
        finally:
            job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        restarted = self.new_service()
        self.assertEqual(await self.reconcile(restarted), [])
        (pending,) = restarted.pending("1")
        self.assertEqual(pending["status"], "sending")
        with self.assertRaisesRegex(RuleError, "Not the expected"):
            await restarted.resolve("1", pending["id"], "777")
        self.assertEqual(len(self.discord.sends), 1)
        finished = await restarted.resolve("1", pending["id"], "100")
        self.assertEqual((finished["status"], finished["thread"]), ("current", "100"))
        self.assertEqual(
            restarted.db.execute(
                "SELECT published_at_s FROM publication_log WHERE post_id=?", (pending["id"],)
            ).fetchone()[0],
            1420070400,
        )
        self.assertEqual(len(self.discord.sends), 1)

    async def test_disk_error_after_discord_success_does_not_duplicate_message(self):
        self.add("Question")
        self.service.db.execute(
            """CREATE TRIGGER fail_receipt BEFORE UPDATE OF message ON posts
               WHEN new.message IS NOT NULL BEGIN SELECT RAISE(ABORT,'disk receipt failed'); END"""
        )
        with self.assertRaises(sqlite3.IntegrityError):
            await self.service.publish("1")
        self.service.db.execute("DROP TRIGGER fail_receipt")
        restarted = self.new_service()
        (pending,) = restarted.pending("1")
        self.assertEqual((pending["status"], pending["message"]), ("sending", None))
        self.assertIsNone(
            restarted.db.execute(
                "SELECT published_at_s FROM publication_log WHERE post_id=?", (pending["id"],)
            ).fetchone()[0]
        )
        self.assertEqual(await self.reconcile(restarted), [])
        self.assertEqual(len(self.discord.sends), 1)
        await restarted.resolve("1", pending["id"], "100")
        self.assertEqual(self.states(), ["used"])

    async def test_database_failure_before_reservation_rolls_back_slot_and_question(self):
        self.add("A")
        self.service.db.execute(
            """CREATE TRIGGER fail_reservation BEFORE UPDATE OF status ON questions
               WHEN new.status='reserved' BEGIN SELECT RAISE(ABORT,'reservation failed'); END"""
        )
        with self.assertRaises(sqlite3.IntegrityError):
            await self.service.publish("1")
        self.assertEqual(self.service.pending("1"), [])
        self.assertEqual(self.states(), ["ready"])
        self.assertEqual(self.discord.sends, [])

    async def test_timeout_holds_and_explicit_retry_can_release(self):
        self.add("Question")
        self.discord.send_error = TimeoutError()
        with self.assertRaisesRegex(RuleError, "needs review"):
            await self.service.publish("1")
        (pending,) = self.service.pending("1")
        self.assertEqual(self.service.queue("1")[0], "needs review")
        self.discord.send_error = None
        with self.assertRaisesRegex(RuleError, "not found"):
            await self.service.resolve("2", pending["id"], None)
        result = await self.service.resolve("1", pending["id"], None)
        self.assertEqual(result["status"], "current")
        self.assertEqual(len(self.discord.sends), 1)

    async def test_next_slots_wait_for_pending_thread_and_resume_without_reposting(self):
        self.add("First")
        self.add("Second")
        self.discord.thread_error = OSError("network")
        with self.assertRaises(OSError):
            await self.service.publish("1")
        self.now += timedelta(days=1)
        self.service = self.new_service()
        with self.assertRaises(OSError):
            await self.service.publish("1")
        self.assertEqual(self.service.queue("1")[0], "recovering")
        self.assertEqual(len(self.discord.sends), 1)
        self.assertEqual(self.states(), ["reserved", "ready"])
        self.now += timedelta(days=1)
        self.discord.thread_error = None
        recovered = await self.service.publish("1")
        self.assertEqual((recovered["body"], recovered["thread"]), ("First", "100"))
        self.assertEqual((await self.service.publish("1"))["body"], "Second")
        self.assertEqual(await self.reconcile(), [])
        self.assertEqual(self.states(), ["used", "used"])
        self.assertEqual(len(self.discord.sends), 2)

    async def test_archive_checkpoints_across_restart_and_stays_logically_closed(self):
        self.add("First")
        post = await self.service.publish("1")
        first_page = [{"id": str(i), "content": f"reply {i}"} for i in range(500, 600)]
        self.discord.pages = [first_page, [{"id": "600", "content": "tail"}]]
        self.now += timedelta(hours=48)
        self.assertEqual(await self.reconcile(), [])
        current = self.service.post("1", post["id"])
        self.assertEqual((current["status"], current["archive_cursor"]), ("archiving", "599"))
        self.assertEqual(self.discord.opened, [])
        self.now += timedelta(minutes=15)
        restarted = self.new_service()
        self.assertEqual(await self.reconcile(restarted), [])
        self.assertEqual(restarted.post("1", post["id"])["status"], "archived")
        self.assertEqual(
            self.discord.cursors,
            [(None, current["archive_cutoff"]), ("599", current["archive_cutoff"])],
        )
        self.assertEqual(self.discord.opened, ["100"])
        self.assertEqual(restarted.db.execute("SELECT count(*) FROM snapshots").fetchone()[0], 101)
        self.assertEqual(await self.reconcile(restarted), [])
        self.assertEqual(len(self.discord.cursors), 2)

    async def test_archive_transport_error_preserves_checkpoint_and_retries(self):
        self.add("First")
        post = await self.service.publish("1")
        self.now += timedelta(days=2)
        self.discord.pages = [OSError("temporary"), [{"id": "900"}]]
        errors = await self.reconcile()
        self.assertEqual(errors[0][0], post["id"])
        self.assertIsInstance(errors[0][1], OSError)
        self.assertEqual(self.service.post("1", post["id"])["status"], "archiving")
        self.assertEqual(await self.reconcile(), [])
        self.assertEqual(self.service.post("1", post["id"])["status"], "archived")

    async def test_deleted_thread_is_marked_missing_without_republishing(self):
        self.add("First")
        post = await self.service.publish("1")
        self.now += timedelta(days=2)
        self.discord.pages = [MissingDiscord()]
        self.assertEqual(await self.reconcile(), [])
        self.assertEqual(self.service.post("1", post["id"])["status"], "missing")
        self.assertEqual(self.states(), ["used"])

    async def test_schedule_change_does_not_move_existing_post_deadlines(self):
        self.add("First")
        self.now += timedelta(days=1)
        post = await self.service.publish("1")
        cat = self.service.catalog
        cat.stop("1")
        cat.set_cadence("1", 60)
        cat.start("1")
        self.now = datetime(2026, 11, 12, 17, 45, tzinfo=UTC)
        self.assertEqual(await self.reconcile(), [])
        self.assertEqual(self.service.post("1", post["id"])["status"], "previous")

    async def test_discard_pending_unblocks_question_without_automatic_resend(self):
        self.now += timedelta(days=1)
        self.add("Question")
        self.discord.thread_error = OSError("missing starter")
        with self.assertRaises(OSError):
            await self.service.publish("1")
        (pending,) = self.service.pending("1")
        restarted = self.new_service()
        await restarted.discard_pending("1", pending["id"])
        self.assertEqual(self.states(), ["ready"])
        self.assertEqual(restarted.pending("1"), [])
        self.assertEqual(restarted.queue("1")[0], "paused")
        self.assertIsNone(await restarted.publish("1"))
        self.assertEqual(len(self.discord.sends), 1)

    async def test_discard_does_not_remove_completed_delivery(self):
        self.add("Question")
        post = await self.service.publish("1")
        with self.assertRaisesRegex(RuleError, "Only pending"):
            await self.service.discard_pending("1", post["id"])
        self.assertEqual(self.states(), ["used"])
        self.assertEqual(self.service.post("1", post["id"])["message"], "100")

    async def test_minute_cadence_archives_due_post_before_checking_steady_threads(self):
        cat = self.service.catalog
        cat.stop("1")
        cat.set_cadence("1", 60)
        first_due = cat.start("1").first_due
        self.now = first_due
        self.add("Old")
        old = await self.service.publish("1")
        self.now += timedelta(hours=48)
        for i in range(17):
            self.add(f"New {i}")
            await self.service.publish("1")
            self.now += timedelta(minutes=1)
        self.assertEqual(await self.reconcile(), [])
        self.assertEqual(self.service.post("1", old["id"])["status"], "archived")
        self.assertEqual(self.discord.opened[0], "100")
        self.assertEqual(len(self.discord.opened), 16)
        self.discord.opened.clear()
        self.assertEqual(await self.reconcile(), [])
        self.assertEqual(self.discord.opened, ["116", "117"])

    async def test_stop_allows_thread_recovery_but_no_new_claims(self):
        self.add("First")
        self.add("Second")
        self.discord.thread_error = OSError("network")
        with self.assertRaises(OSError):
            await self.service.publish("1")
        self.service.catalog.stop("1")
        self.discord.thread_error = None
        self.now += timedelta(days=1)
        restarted = self.new_service()
        self.assertIsNone(await restarted.publish("1"))
        self.assertEqual(await self.reconcile(restarted), [])
        self.assertIsNone(await restarted.publish("1"))
        self.assertEqual(len(self.discord.sends), 1)
        self.assertEqual(self.states(), ["used", "ready"])
