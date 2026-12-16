import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from qotd.catalog import Catalog
from qotd.rules import RuleError, Schedule
from qotd.store import Store

NOW = datetime(2026, 11, 11, 15, 30, tzinfo=UTC)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "state.sqlite3"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.catalog = Catalog(self.store, lambda: NOW)

    def add(self, body, status="ready", guild="1", deck=None):
        return self.catalog.add(guild, "99", body, deck, status)

    def bodies(self, guild="1", deck=None):
        return [q["body"] for q in self.catalog.questions(guild, deck)]

    def test_only_valid_start_with_channel_arms_timer(self):
        self.assertIsNone(self.catalog.schedule("1"))
        self.assertEqual(self.catalog.settings("1")["cadence_seconds"], 86400)
        self.catalog.set_cadence("1", 1)
        with self.assertRaisesRegex(RuleError, "delivery channel"):
            self.catalog.start("1")
        self.catalog.set_channel("1", "30")
        for bad in ("bad", "2026-11-11 15:29:59", "2027-11-12 15:30", True):
            with self.subTest(bad=bad), self.assertRaises(RuleError):
                self.catalog.start("1", bad)
        self.assertIsNone(self.catalog.schedule("1"))
        self.assertEqual(
            self.catalog.start("1", "2026-11-11 15:30:15"), Schedule(NOW + timedelta(seconds=15), 1)
        )

    def test_timer_cannot_be_replaced_or_cadence_changed_without_stopping(self):
        self.catalog.set_channel("1", "30")
        original = self.catalog.start("1")
        with self.assertRaisesRegex(RuleError, "already set"):
            self.catalog.start("1")
        with self.assertRaisesRegex(RuleError, "Stop"):
            self.catalog.set_cadence("1", 1)
        self.catalog.set_cadence("1", 86400)
        self.assertEqual(self.catalog.schedule("1"), original)
        self.catalog.stop("1")
        self.catalog.stop("1")
        self.catalog.set_cadence("1", 1)
        self.assertIsNone(self.catalog.schedule("1"))
        self.assertEqual(
            self.catalog.start("1", "2026-11-11 15:30:07"), Schedule(NOW + timedelta(seconds=7), 1)
        )

    def test_deck_activation_does_not_accept_empty_key(self):
        with self.assertRaisesRegex(RuleError, "Deck not found"):
            self.catalog.activate("1", "")
        self.assertEqual(self.catalog.deck("1")["key"], "default")

    def test_switching_decks_cannot_inherit_an_existing_timer(self):
        self.catalog.set_channel("1", "30")
        original = self.catalog.start("1")
        self.catalog.put_deck("1", "new", "New", "31")
        self.catalog.activate("1", "default")
        with self.assertRaisesRegex(RuleError, "Stop"):
            self.catalog.activate("1", "new")
        self.assertEqual(self.catalog.schedule("1"), original)
        self.catalog.stop("1")
        self.catalog.activate("1", "new")
        self.assertIsNone(self.catalog.schedule("1"))

    def test_reorder_keeps_unlisted_ids_in_relative_order(self):
        original = [self.add(body)["id"] for body in ["A", "B", "C", "D"]]
        self.catalog.reorder("1", "default", [4, 2])
        rows = self.catalog.questions("1")
        self.assertEqual([row["id"] for row in rows], [original[i] for i in (3, 1, 0, 2)])
        self.assertEqual([row["display_id"] for row in rows], [1, 2, 3, 4])

    def test_bad_reorder_keeps_catalog_unchanged(self):
        self.add("A")
        self.add("B")
        for bad in ([], [2, 2], [2, 3], [0], [True]):
            with self.subTest(bad=bad), self.assertRaises(RuleError):
                self.catalog.reorder("1", "default", bad)
            self.assertEqual(self.bodies(), ["A", "B"])

    def test_batch_is_all_or_nothing(self):
        with self.assertRaises(RuleError):
            self.catalog.add_batch("1", "99", "default", ["Good", " "])
        self.assertEqual(self.bodies(), [])
        self.assertEqual(self.catalog.add_batch("1", "99", "default", ["A", "B"]), 2)
        self.assertEqual(self.bodies(), ["A", "B"])

    def test_move_requires_ready_and_recovers_used_before_mutable(self):
        self.add("Draft", "draft")
        self.add("Ready")
        used = self.add("Used")
        self.store.db.execute("UPDATE questions SET status='used' WHERE id=?", (used["id"],))
        with self.assertRaisesRegex(RuleError, "Only ready"):
            self.catalog.change("1", "default", 1, "next")
        self.assertEqual(self.catalog.change("1", "default", 2, "next"), 1)
        self.assertEqual(self.catalog.change("1", "default", 3, "recover"), 1)
        self.assertEqual(self.bodies(), ["Used", "Ready", "Draft"])
        with self.assertRaisesRegex(RuleError, "Only used"):
            self.catalog.change("1", "default", 1, "recover")

    def test_immutable_edit_delete_and_next_rejected(self):
        for status in ("used", "reserved"):
            item = self.add(status)
            self.store.db.execute("UPDATE questions SET status=? WHERE id=?", (status, item["id"]))
            for action in ("edit", "remove", "next"):
                with self.assertRaisesRegex(RuleError, "cannot be changed"):
                    self.catalog.change("1", "default", item["display_id"], action, "New", "ready")
        self.assertEqual(self.bodies(), ["used", "reserved"])

    def test_edit_trim_and_removal_reindexes(self):
        self.add("A")
        retained = self.add("B")
        self.catalog.edit("1", "default", 2, " C ", "draft")
        self.catalog.change("1", "default", 1, "remove")
        (row,) = self.catalog.questions("1")
        self.assertEqual(
            (row["id"], row["display_id"], row["body"], row["status"]),
            (retained["id"], 1, "C", "draft"),
        )

    def test_guild_and_deck_isolation(self):
        self.add("one")
        self.add("two", guild="2")
        self.catalog.put_deck("1", "other", "Other")
        self.add("other", deck="other")
        self.catalog.set_role("1", "9", True)
        self.assertEqual(self.catalog.roles("2"), set())
        self.catalog.change("2", "default", 1, "remove")
        self.catalog.remove_deck("1", "other")
        self.assertEqual(self.bodies(), ["one"])
        self.assertEqual(self.bodies("2"), [])
        with self.assertRaisesRegex(RuleError, "Deck not found"):
            self.catalog.deck("1", "other")

    def test_roles_are_idempotent_and_removable(self):
        self.catalog.set_role("1", "9", True)
        self.catalog.set_role("1", "9", True)
        self.assertEqual(self.catalog.roles("1"), {"9"})
        self.catalog.set_role("1", "9", False)
        self.assertEqual(self.catalog.roles("1"), set())

    def test_unknown_schema_is_rejected(self):
        other = self.path.with_name("unknown.sqlite3")
        with sqlite3.connect(other) as db:
            db.execute("PRAGMA user_version=77")
        with self.assertRaisesRegex(RuntimeError, "Unsupported"):
            Store(other)

    def test_unversioned_foreign_database_is_untouched(self):
        other = self.path.with_name("foreign.sqlite3")
        with sqlite3.connect(other) as db:
            db.execute("CREATE TABLE existing (id)")
            db.execute("INSERT INTO existing VALUES (42)")
        with self.assertRaisesRegex(RuntimeError, "existing unversioned"):
            Store(other)
        with sqlite3.connect(other) as db:
            self.assertEqual(db.execute("SELECT id FROM existing").fetchone()[0], 42)

    def test_settings_and_question_persist_across_connections(self):
        self.catalog.set_cadence("1", 12)
        self.catalog.set_channel("1", "30")
        self.catalog.start("1", "2026-11-11 15:30:03")
        self.add("persist")
        peer = Store(self.path)
        self.addCleanup(peer.close)
        reader = Catalog(peer, lambda: NOW)
        self.assertEqual(reader.schedule("1"), Schedule(NOW + timedelta(seconds=3), 12))
        self.assertEqual(reader.questions("1")[0]["body"], "persist")

    def test_deck_names_are_unique_within_each_guild(self):
        self.catalog.put_deck("1", "music", "Music")
        self.catalog.put_deck("2", "sounds", "music")
        self.catalog.put_deck("1", "music", "MUSIC")
        with self.assertRaisesRegex(RuleError, "must be unique"):
            self.catalog.put_deck("1", "other", "music")
        self.assertEqual(self.catalog.deck("1", "music")["name"], "MUSIC")
