import unittest
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import discord

from scripts.export_question_feedback import FIRST_MESSAGE_ID, question_row


def message(identifier, author_id, title, description, footer=""):
    embed = discord.Embed(title=title, description=description)
    embed.set_footer(text=footer)
    return SimpleNamespace(
        id=identifier,
        author=SimpleNamespace(id=author_id, name="Source Bot"),
        created_at=datetime(2025, 5, 25, 21, tzinfo=timezone(-timedelta(hours=3))),
        embeds=[embed],
    )


class ExportTests(unittest.TestCase):
    def test_three_formats_preserve_question_timestamp_and_source(self):
        cases = [
            (713586207119900693, "☆ question!! ☆", "What's your favorite type of day?"),
            (1275472589375930418, "Question Of The Day", "What do you love learning about?"),
            (1400938806785609798, "☆ question!! ☆", "what quality do you admire?"),
        ]
        for offset, (author, title, question) in enumerate(cases):
            with self.subTest(author=author):
                source = message(
                    FIRST_MESSAGE_ID + offset,
                    author,
                    title,
                    f"\n{question}\n\nPreset Question\n170 presets left",
                    "Card: a0dxcz",
                )
                row = question_row(source)
                self.assertEqual(row[1], datetime(2025, 5, 26, tzinfo=UTC).isoformat())
                self.assertEqual(row[4], question)
                self.assertEqual(row[6], source.embeds[0].description)
                self.assertEqual(row[7], "Card: a0dxcz")
                self.assertTrue(row[8].endswith(f"/{source.id}"))
        self.assertIsNone(question_row(message(7, 123, "☆ question!! ☆", "Other")))
        self.assertIsNone(question_row(message(8, cases[0][0], "Other", "Other")))


if __name__ == "__main__":
    unittest.main()
