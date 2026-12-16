import argparse
import csv
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import discord

from scripts.export_question_feedback import CHANNEL_ID, FIRST_MESSAGE_ID, GUILD_ID, HEADERS, run

FIRST = FIRST_MESSAGE_ID
SECOND = FIRST + 10
CSV_ONLY = FIRST + 20
BOT_ID = 713586207119900693
NOW = datetime(2025, 5, 26, tzinfo=UTC)


def message(identifier, *, channel=CHANNEL_ID, author=1, question=None, content="", reply=None):
    embed = [discord.Embed(title="Question of the Day", description=question)] if question else []
    reference = None
    if reply:
        reference = SimpleNamespace(
            message_id=reply[0], channel_id=reply[1], guild_id=GUILD_ID,
            type=discord.MessageReferenceType.default,
        )
    return SimpleNamespace(
        id=identifier, author=SimpleNamespace(id=author, bot=author == BOT_ID, name="Example bot"),
        type=discord.MessageType.reply if reply else discord.MessageType.default,
        webhook_id=None, is_system=lambda: False, embeds=embed, content=content,
        created_at=NOW, edited_at=None, attachments=[], reactions=[], reference=reference,
        jump_url=f"https://discord.com/channels/{GUILD_ID}/{channel}/{identifier}",
    )


class Channel:
    def __init__(self, identifier, messages, *, private=False):
        self.id = identifier
        self.messages = messages
        self.parent_id = CHANNEL_ID
        self.type = discord.ChannelType.private_thread if private else discord.ChannelType.public_thread
        self.active = []
        self.archived = []
        self.calls = []
        self.guild = SimpleNamespace(id=GUILD_ID, active_threads=self.active_threads)

    async def active_threads(self):
        return self.active

    async def archived_threads(self, *, limit):
        assert limit is None
        for thread in self.archived:
            yield thread

    async def history(self, *, limit, after, before, oldest_first):
        self.calls.append((after.id, oldest_first))
        batch = [m for m in self.messages if after.id < m.id < before.id]
        for item in batch[:limit]:
            yield item


def inventory_row(identifier, text):
    return (
        str(identifier), NOW.isoformat(), str(BOT_ID), "Example bot", text,
        "Question of the Day", text, "", f"https://discord.com/channels/{GUILD_ID}/{CHANNEL_ID}/{identifier}",
    )


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file))


class FeedbackExportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = self.root / "history.sqlite3"
        self.inventory = self.root / "questions.csv"
        self.args = argparse.Namespace(
            output_dir=self.root, batch=2, interval=0.001, timeout=5, export_only=False
        )
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executescript("""
                CREATE TABLE questions (
                    message_id TEXT PRIMARY KEY, created_at_utc TEXT NOT NULL,
                    bot_id TEXT NOT NULL, bot_name TEXT NOT NULL, question TEXT NOT NULL,
                    title TEXT NOT NULL, description TEXT NOT NULL, footer TEXT NOT NULL,
                    url TEXT NOT NULL
                );
                CREATE TABLE progress (
                    channel_id TEXT PRIMARY KEY, last_message_id TEXT NOT NULL
                );
            """)
            db.execute("INSERT INTO questions VALUES (?,?,?,?,?,?,?,?,?)", inventory_row(FIRST, "Database only?"))
            db.execute("INSERT INTO progress VALUES (?,?)", (str(CHANNEL_ID), str(SECOND + 100)))
        with self.inventory.open("w", encoding="utf-8", newline="") as file:
            csv.writer(file).writerows([HEADERS, inventory_row(CSV_ONLY, "CSV only?")])

    def run_fake(self, parent, *, content_enabled=True):
        class Client:
            application = SimpleNamespace(flags=SimpleNamespace(
                gateway_message_content=False, gateway_message_content_limited=content_enabled
            ))

            def __init__(self, *, intents):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def login(self, token):
                assert token == "fixture-token"

            async def fetch_channel(self, identifier):
                assert identifier == CHANNEL_ID
                return parent

        with (
            patch("scripts.export_question_feedback.discord.Client", Client),
            patch("scripts.export_question_feedback.discord.TextChannel", Channel),
        ):
            run(self.args, "fixture-token")

    def test_merges_inventory_and_links_feedback_on_replay(self):
        first = message(FIRST, author=BOT_ID, question="Edited on Discord?")
        second = message(SECOND, author=BOT_ID, question="New question?")
        first.reactions = [SimpleNamespace(emoji="👎🏽", count=2), SimpleNamespace(emoji="👍", count=4)]
        parent = Channel(CHANNEL_ID, [
            first,
            message(FIRST + 1, content="Direct", reply=(FIRST, CHANNEL_ID)),
            message(FIRST + 2, author=2, content="Reply to reply", reply=(FIRST + 1, CHANNEL_ID)),
            message(FIRST + 3, author=3, content="Wrong channel", reply=(FIRST, CHANNEL_ID + 1)),
            message(FIRST + 4, author=3, content="Unrelated"),
            second,
        ])
        archived = Channel(FIRST, [
            message(FIRST + 5, channel=FIRST, content="=1+1"),
            message(FIRST + 8, channel=FIRST, author=BOT_ID, content="Bot message"),
        ])
        active = Channel(SECOND, [message(SECOND + 1, channel=SECOND, content="Active thread")])
        private = Channel(SECOND + 2, [], private=True)
        parent.archived = [archived, active]
        parent.active = [active, private]

        self.run_fake(parent)

        self.assertEqual(
            parent.calls, [(cursor, True) for cursor in (FIRST - 1, FIRST + 1, FIRST + 3, SECOND)]
        )
        self.assertEqual(len(active.calls), 1)
        self.assertEqual(private.calls, [])
        questions = {row["message_id"]: row for row in read_csv(self.inventory)}
        self.assertEqual(set(questions), {str(FIRST), str(SECOND), str(CSV_ONLY)})
        self.assertEqual(questions[str(FIRST)]["question"], "Database only?")
        self.assertTrue(all(row["created_at_utc"] == NOW.isoformat() for row in questions.values()))
        self.assertEqual(questions[str(FIRST)]["linked_message_count"], "5")
        self.assertEqual(questions[str(FIRST)]["unique_respondent_count"], "3")
        self.assertEqual(questions[str(FIRST)]["reaction_count"], "6")
        self.assertEqual(questions[str(FIRST)]["thumbs_down_count"], "2")
        self.assertEqual(questions[str(CSV_ONLY)]["thumbs_down_count"], "")
        feedback = {row["message_id"]: row for row in read_csv(self.root / "feedback.csv")}
        self.assertEqual(len(feedback), 6)
        self.assertEqual(feedback[str(FIRST + 1)]["link_method"], "reply")
        for offset in (2, 3, 4):
            self.assertEqual(feedback[str(FIRST + offset)]["question_id"], str(FIRST))
            self.assertEqual(feedback[str(FIRST + offset)]["link_method"], "channel_window")
        self.assertEqual(feedback[str(FIRST + 5)]["link_method"], "thread")
        self.assertEqual(feedback[str(FIRST + 5)]["content"], "'=1+1")
        self.assertEqual(feedback[str(SECOND + 1)]["question_id"], str(SECOND))

        first.reactions = []
        archived.messages.append(message(FIRST + 9, channel=FIRST, author=3, content="New reply"))
        self.run_fake(parent)
        questions = {row["message_id"]: row for row in read_csv(self.inventory)}
        self.assertEqual(questions[str(FIRST)]["linked_message_count"], "6")
        self.assertEqual(questions[str(FIRST)]["thumbs_down_count"], "0")
        self.assertEqual(len(read_csv(self.root / "feedback.csv")), 7)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT last_message_id FROM progress").fetchone()[0], str(SECOND + 100))
            self.assertEqual(
                db.execute("SELECT content FROM feedback_messages WHERE message_id=?", (str(FIRST + 5),)).fetchone(),
                ("=1+1",),
            )

    def test_channel_boundary_and_explicit_reply_take_precedence(self):
        parent = Channel(CHANNEL_ID, [
            message(FIRST, author=BOT_ID, question="First?"),
            message(SECOND - 1, content="Just before the next question"),
            message(SECOND, author=BOT_ID, question="Second?"),
            message(SECOND + 1, content="Just after the next question"),
            message(SECOND + 2, reply=(FIRST, CHANNEL_ID)),
            message(SECOND + 3, reply=(SECOND + 2, CHANNEL_ID)),
            message(SECOND + 4, reply=(FIRST, CHANNEL_ID + 1)),
            message(SECOND + 5, reply=(CSV_ONLY, CHANNEL_ID)),
            message(CSV_ONLY + 1, content="After the last inventoried question"),
        ])
        parent.archived = [
            Channel(FIRST, [message(SECOND + 6, channel=FIRST, reply=(SECOND, CHANNEL_ID))]),
            Channel(FIRST + 8, [
                message(SECOND + 7, channel=FIRST + 8, reply=(FIRST, CHANNEL_ID)),
                message(SECOND + 8, channel=FIRST + 8, reply=(SECOND + 7, FIRST + 8)),
                message(SECOND + 9, channel=FIRST + 8, content="Unrelated thread message"),
            ]),
        ]
        with closing(sqlite3.connect(self.database)) as db:
            # An existing export may already have a view under this name.
            db.execute("CREATE VIEW feedback_links AS SELECT NULL, NULL, NULL WHERE 0")

        self.run_fake(parent)

        expected = {
            SECOND - 1: (str(FIRST), "channel_window"),
            SECOND + 1: (str(SECOND), "channel_window"),
            SECOND + 2: (str(FIRST), "reply"),
            SECOND + 3: (str(SECOND), "channel_window"),
            SECOND + 4: (str(SECOND), "channel_window"),
            SECOND + 5: (str(SECOND), "channel_window"),
            SECOND + 6: (str(FIRST), "thread"),
            SECOND + 7: (str(FIRST), "reply"),
            SECOND + 8: (str(FIRST), "reply_chain"),
            SECOND + 9: ("", ""),
            CSV_ONLY + 1: (str(CSV_ONLY), "channel_window"),
        }
        feedback = read_csv(self.root / "feedback.csv")
        self.assertEqual(len(feedback), len(expected))
        self.assertEqual(
            {int(row["message_id"]): (row["question_id"], row["link_method"]) for row in feedback},
            expected,
        )

    def test_export_only_recovers_missing_timestamps_from_both_sources(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE questions SET created_at_utc = ?", (" \t",))
        with self.inventory.open("w", encoding="utf-8", newline="") as file:
            row = inventory_row(CSV_ONLY, "CSV only?")
            csv.writer(file).writerows([HEADERS, (row[0], "", *row[2:])])

        self.args.export_only = True
        run(self.args, "")
        run(self.args, "")

        rows = read_csv(self.inventory)
        self.assertEqual(
            [(row["message_id"], row["created_at_utc"]) for row in rows],
            [
                (str(identifier), "2025-05-26T11:12:12.220000+00:00")
                for identifier in (FIRST, CSV_ONLY)
            ],
        )

    def test_interrupted_collection_leaves_existing_exports_intact(self):
        class BrokenThread(Channel):
            async def history(self, **kwargs):
                raise TimeoutError("fixture")
                yield

        parent = Channel(CHANNEL_ID, [
            message(FIRST, author=BOT_ID, question="First?"),
            message(SECOND, author=BOT_ID, question="New?"),
        ])
        parent.archived = [BrokenThread(SECOND, [])]
        original = self.inventory.read_bytes()

        with self.assertRaises(TimeoutError):
            self.run_fake(parent)
        self.assertEqual(self.inventory.read_bytes(), original)
        self.assertFalse((self.root / "feedback.csv").exists())
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT message_id FROM questions").fetchall(), [(str(FIRST),)])

    def test_rejects_disabled_message_content_and_conflicting_inventory(self):
        parent = Channel(CHANNEL_ID, [])
        with self.assertRaisesRegex(ValueError, "Enable Message Content"):
            self.run_fake(parent, content_enabled=False)
        self.assertEqual(parent.calls, [])

        with self.inventory.open("a", encoding="utf-8", newline="") as file:
            csv.writer(file).writerow(inventory_row(FIRST, "Conflicting question?"))
        self.args.export_only = True
        with self.assertRaisesRegex(ValueError, "Conflicting source fields"):
            run(self.args, "")
