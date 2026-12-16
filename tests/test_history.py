import sqlite3
import tempfile
import unittest
from datetime import UTC, date, datetime
from pathlib import Path

from qotd.catalog import Catalog
from qotd.history import Collected, History, HistoryMessage, extract, render_history
from qotd.store import Store

WHEN = datetime(2026, 11, 11, tzinfo=UTC)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "test.sqlite3")
        self.addCleanup(self.store.close)
        self.catalog = Catalog(self.store, lambda: WHEN)
        self.history = History(self.catalog, Path(tmp.name) / "backups")

    def record(self, message, body, day=11):
        return Collected(message, "8", "7", WHEN.replace(day=day).isoformat(), "Question!", body)

    def test_extract_first_nonempty_line_and_skip_nonmatching_or_empty_embeds(self):
        message = HistoryMessage(
            "101",
            "77",
            WHEN,
            (
                ("other", "Ignore"),
                ("QuesTion Of The Day", " "),
                ("☆ QUESTION!! ☆", "\n My  question?\nMeta"),
            ),
        )
        result = extract(message, "9", {"77"}, date(2026, 11, 11))
        self.assertEqual(
            (result.message, result.body, result.channel), ("101", "My question?", "9")
        )
        self.assertIsNone(extract(message, "9", {"88"}))
        self.assertIsNone(extract(message, "9", {"77"}, date(2026, 11, 12)))
        self.assertIsNone(extract(message, "9", set(), patterns=(" ",)))

    def test_collect_is_idempotent_by_guild_and_source_message(self):
        one = self.record("100", "One")
        two = self.record("101", "One")
        self.assertEqual(self.history.save("1", [one, one, two]), 2)
        self.assertEqual(self.history.save("1", [one, two]), 0)
        self.assertEqual(self.history.save("2", [one]), 1)
        self.assertEqual(self.history.records("1"), [one, two])
        self.assertEqual(self.history.records("2"), [one])

    def test_import_saves_backup_then_replaces_mutable_matches_in_chronological_order(self):
        self.catalog.add("1", "7", "Still ready")
        self.catalog.add("1", "7", " alreadY  asked ", status="draft")
        self.catalog.add("1", "7", "Repeated?")
        older = self.record("10", "Already asked", 9)
        recent = self.record("11", "Repeated?", 10)
        dupe = self.record("12", "REPEATED?", 11)
        self.catalog.add("2", "7", "Repeated?")
        stored, imported, matches, deleted, backup = self.history.import_into(
            "1",
            "default",
            "7",
            [dupe, recent, older],
        )
        self.assertEqual((stored, imported, matches, deleted), (3, 2, 2, 2))
        self.assertEqual(backup.read_text(), "Already asked\nRepeated?\nREPEATED?\n")
        self.assertEqual(
            [(q["body"], q["status"], q["used_at"]) for q in self.catalog.questions("1")],
            [
                ("Already asked", "used", older.created_at),
                ("Repeated?", "used", recent.created_at),
                ("Still ready", "ready", None),
            ],
        )
        self.assertEqual(self.catalog.questions("2")[0]["body"], "Repeated?")
        self.assertEqual(
            self.history.import_into("1", "default", "7", [older, recent])[:4], (0, 0, 2, 0)
        )

    def test_stored_history_dedup_keeps_immutable_rows(self):
        self.history.import_into("1", "default", "7", [self.record("10", "Existing")])
        self.catalog.add("1", "7", "Existing ", status="disabled")
        self.catalog.add("1", "7", "Keep")
        self.assertEqual(self.history.dedup("1", "default"), (2, 1))
        self.assertEqual([q["body"] for q in self.catalog.questions("1")], ["Existing", "Keep"])

    def test_backup_failure_leaves_deck_unchanged_and_history_retrievable(self):
        self.catalog.add("1", "7", "Existing")
        self.history.backup_dir.write_text("not a directory")
        with self.assertRaises(OSError):
            self.history.import_into("1", "default", "7", [self.record("10", "Existing")])
        self.assertEqual(self.catalog.questions("1")[0]["status"], "ready")
        self.assertEqual(render_history(self.history.records("1")), "Existing\n")

    def test_database_failure_mid_import_rolls_back_deck_mutations_only(self):
        existing = self.catalog.add("1", "7", "Existing")
        self.store.db.execute(
            """CREATE TRIGGER fail_import BEFORE INSERT ON questions
               WHEN new.status='used' BEGIN SELECT RAISE(ABORT,'insert failed'); END"""
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.history.import_into("1", "default", "7", [self.record("10", "Existing")])
        self.assertEqual(self.catalog.questions("1")[0]["id"], existing["id"])
        self.assertEqual(len(list(self.history.backup_dir.glob("*.txt"))), 1)
        self.assertEqual(len(self.history.records("1")), 1)
