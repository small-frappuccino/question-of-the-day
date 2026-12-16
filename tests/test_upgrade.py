import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from qotd.catalog import Catalog
from qotd.store import Store

SCHEMA_V1 = Path(__file__).parent / "fixtures" / "schema-v1.sql"
NOW = datetime(2026, 11, 11, 15, 30, tzinfo=UTC)


class DatabaseUpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "qotd.sqlite3"
        with sqlite3.connect(self.path) as db:
            db.executescript(SCHEMA_V1.read_text())
            db.execute(
                "INSERT INTO guilds (id,hour,minute,suppressed_slot) VALUES ('1',17,30,'2026-11-10')"
            )
            db.execute("INSERT INTO decks VALUES ('1','default','Original','30',1)")
            db.execute("INSERT INTO roles VALUES ('1','8')")
            db.execute(
                """INSERT INTO questions (id,guild,deck,position,body,status,actor)
                   VALUES (12,'1','default',1,'Legacy question','used','8')"""
            )
            db.execute(
                """INSERT INTO posts (
                     id,guild,deck,deck_name,question,display_id,body,remaining,channel,mode,
                     slot,status,previous_at,archive_at,message,thread
                   ) VALUES (
                     11,'1','default','Original',12,1,'Legacy question',0,'30','manual',
                     '2026-11-10','current','2026-11-11T17:30:00+00:00',
                     '2026-11-12T17:30:00+00:00','100','100'
                   )"""
            )
            db.execute("INSERT INTO snapshots VALUES (11,'110','{}')")

    def test_old_database_refuses_startup_without_explicit_upgrade(self):
        with self.assertRaisesRegex(RuntimeError, "upgrade-database"):
            Store(self.path)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT enabled FROM decks").fetchone()[0], 1)

    def test_upgrade_preserves_old_rows_and_never_arms_from_legacy_enabled_flag(self):
        upgraded = Store(self.path, upgrade=True)
        upgraded.close()
        store = Store(self.path)
        self.addCleanup(store.close)
        catalog = Catalog(store, lambda: NOW)
        self.assertIsNone(catalog.schedule("1"))
        self.assertIsNone(catalog.settings("1")["suppressed_slot"])
        self.assertEqual(catalog.settings("1")["cadence_seconds"], 86400)
        self.assertEqual(catalog.deck("1")["channel"], "30")
        self.assertEqual(catalog.roles("1"), {"8"})
        self.assertEqual(catalog.questions("1")[0]["body"], "Legacy question")
        post = store.db.execute("SELECT * FROM posts").fetchone()
        self.assertEqual((post["id"], post["mode"], post["slot"]), (11, "manual", "2026-11-10"))
        self.assertEqual(post["archive_at"], "2026-11-12T17:30:00+00:00")
        self.assertEqual(store.db.execute("SELECT count(*) FROM snapshots").fetchone()[0], 1)
        self.assertEqual(
            catalog.start("1", "2026-11-11 15:34").first_due, NOW + timedelta(minutes=4)
        )
        # Running the upgrade command on the current database does not stop an active timer.
        Store(self.path, upgrade=True).close()
        self.assertEqual(catalog.schedule("1").first_due, NOW + timedelta(minutes=4))

    def test_schema_upgrade_rolls_back_if_update_fails(self):
        self.check_rollback(1)

    def prepare_minutes_schema(self):
        with sqlite3.connect(self.path) as db:
            db.execute(
                "ALTER TABLE guilds ADD COLUMN cadence_minutes INTEGER NOT NULL DEFAULT 1440 CHECK(cadence_minutes BETWEEN 1 AND 525600)"
            )
            db.execute("ALTER TABLE guilds ADD COLUMN first_due_at TEXT")
            db.execute("UPDATE guilds SET cadence_minutes=2, first_due_at=?", (NOW.isoformat(),))
            db.execute("INSERT INTO guilds(id, cadence_minutes) VALUES ('2',525600)")
            db.execute("PRAGMA user_version=2")

    def test_minutes_upgrade_preserves_running_and_stopped_timers(self):
        self.prepare_minutes_schema()
        with self.assertRaisesRegex(RuntimeError, "upgrade-database"):
            Store(self.path)
        Store(self.path, upgrade=True).close()
        store = Store(self.path, upgrade=True)
        self.addCleanup(store.close)
        catalog = Catalog(store, lambda: NOW)
        self.assertEqual(catalog.schedule("1").next_due(NOW), NOW + timedelta(minutes=2))
        self.assertEqual(catalog.settings("1")["first_due_at"], NOW.isoformat())
        self.assertEqual(catalog.settings("1")["suppressed_slot"], "2026-11-10")
        self.assertIsNone(catalog.schedule("2"))
        self.assertEqual(catalog.settings("2")["cadence_seconds"], 31536000)
        self.assertEqual(
            store.db.execute("SELECT message,thread FROM posts").fetchone()[:], ("100", "100")
        )
        self.assertEqual(store.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_minutes_upgrade_rolls_back_if_conversion_fails(self):
        self.prepare_minutes_schema()
        self.check_rollback(2)

    def test_v3_upgrade_backfills_known_times_and_preserves_active_subsecond_anchor(self):
        anchor = "2026-11-11T18:30:15.999999+00:00"
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE guilds ADD COLUMN cadence_seconds INTEGER DEFAULT 86400")
            db.execute("ALTER TABLE guilds ADD COLUMN first_due_at TEXT")
            db.execute("UPDATE guilds SET first_due_at=?", (anchor,))
            db.execute(
                "UPDATE posts SET mode='scheduled', slot=?,message='1570158745747456001'", (anchor,)
            )
            db.execute("PRAGMA user_version=3")
        with self.assertRaisesRegex(RuntimeError, "upgrade-database"):
            Store(self.path)
        Store(self.path, upgrade=True).close()
        store = Store(self.path, upgrade=True)
        self.addCleanup(store.close)
        self.assertEqual(store.db.execute("SELECT first_due_at FROM guilds").fetchone()[0], anchor)
        self.assertEqual(store.db.execute("SELECT slot FROM posts").fetchone()[0], anchor)
        self.assertEqual(
            store.db.execute("SELECT * FROM publication_log").fetchone()[:],
            (11, 1794421815, None, None, 1794425417),
        )

    def check_rollback(self, version):
        with sqlite3.connect(self.path) as db:
            db.execute(
                """CREATE TRIGGER fail_upgrade BEFORE UPDATE ON guilds
                   BEGIN SELECT RAISE(ABORT,'migration rejected'); END"""
            )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "migration rejected"):
            Store(self.path, upgrade=True)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], version)
            cols = {row[1] for row in db.execute("PRAGMA table_info(guilds)")}
            self.assertEqual("first_due_at" in cols, version == 2)
            self.assertNotIn("cadence_seconds", cols)
            self.assertEqual(
                db.execute("SELECT suppressed_slot FROM guilds").fetchone()[0], "2026-11-10"
            )

    def test_upgrade_cli_requires_no_discord_credentials(self):
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"QOTD_TOKEN", "QOTD_GUILD_IDS"}
        }
        command = [sys.executable, "-m", "qotd", "--upgrade-database", "--data-dir"]
        missing = self.path.parent / "absent"
        result = subprocess.run([*command, str(missing)], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse(missing.exists())
        result = subprocess.run(
            [*command, str(self.path.parent)],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertIsNone(db.execute("SELECT first_due_at FROM guilds").fetchone()[0])
