"""Export historical QOTD posts, replies and reactions in one pass."""

import argparse
import asyncio
import csv
import fcntl
import json
import math
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

import discord

GUILD_ID = 1375650791251120179
CHANNEL_ID = 1376373100622512148
FIRST_MESSAGE_ID = 1376518279140741191  # 2025-05-26; inclusive
BOT_IDS = {713586207119900693, 1275472589375930418, 1400938806785609798}
TITLES = ("question!!", "question of the day")
HEADERS = (
    "message_id",
    "created_at_utc",
    "bot_id",
    "bot_name",
    "question",
    "title",
    "description",
    "footer",
    "url",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
    message_id TEXT PRIMARY KEY, created_at_utc TEXT NOT NULL,
    bot_id TEXT NOT NULL, bot_name TEXT NOT NULL, question TEXT NOT NULL,
    title TEXT NOT NULL, description TEXT NOT NULL, footer TEXT NOT NULL,
    url TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS feedback_messages (
    message_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    edited_at_utc TEXT,
    author_id TEXT NOT NULL,
    reply_to_message_id TEXT,
    reply_to_channel_id TEXT,
    content TEXT NOT NULL,
    attachment_count INTEGER NOT NULL,
    reactions_json TEXT NOT NULL,
    url TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS feedback_by_reply
    ON feedback_messages(reply_to_message_id, reply_to_channel_id);
CREATE TABLE IF NOT EXISTS question_reactions (
    message_id TEXT PRIMARY KEY REFERENCES questions(message_id),
    reaction_count INTEGER NOT NULL,
    thumbs_down_count INTEGER NOT NULL,
    reactions_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS questions_by_id_order ON questions(printf('%20s', message_id));
"""

# Discord IDs are unsigned 64-bit integers stored as text. Padding makes text
# comparisons follow numeric order, including within a single millisecond.
# A question's own thread takes priority over a direct reply to another question.
# In the main channel, fall back to the most recent preceding question.
# Other threads can inherit a link by following the reply chain.
FEEDBACK_LINKS = f"""
CREATE VIEW feedback_links AS
WITH RECURSIVE
    candidates AS (
        SELECT m.message_id, m.channel_id, thread.message_id AS thread_question_id,
            reply.message_id AS reply_question_id,
            CASE WHEN m.channel_id = '{CHANNEL_ID}' AND reply.message_id IS NULL THEN (
                SELECT q.message_id FROM questions q
                WHERE printf('%20s', q.message_id) < printf('%20s', m.message_id)
                ORDER BY printf('%20s', q.message_id) DESC LIMIT 1
            ) END AS window_question_id
        FROM feedback_messages m
        LEFT JOIN questions thread ON thread.message_id = m.channel_id
        LEFT JOIN questions reply
            ON reply.message_id = m.reply_to_message_id
            AND m.reply_to_channel_id = '{CHANNEL_ID}'
            AND printf('%20s', reply.message_id) < printf('%20s', m.message_id)
    ),
    seeds(message_id, channel_id, question_id, link_method) AS (
        SELECT message_id, channel_id,
            COALESCE(thread_question_id, reply_question_id, window_question_id),
            CASE
                WHEN thread_question_id IS NOT NULL THEN 'thread'
                WHEN reply_question_id IS NOT NULL THEN 'reply'
                ELSE 'channel_window'
            END
        FROM candidates
        WHERE COALESCE(thread_question_id, reply_question_id, window_question_id) IS NOT NULL
    ),
    links(message_id, channel_id, question_id, link_method) AS (
        SELECT * FROM seeds
        UNION ALL
        SELECT m.message_id, m.channel_id, links.question_id, 'reply_chain'
        FROM links JOIN feedback_messages m
            ON m.reply_to_message_id = links.message_id
            AND m.reply_to_channel_id = links.channel_id
        WHERE m.channel_id <> '{CHANNEL_ID}'
            AND printf('%20s', links.message_id) < printf('%20s', m.message_id)
            AND NOT EXISTS (SELECT 1 FROM seeds WHERE message_id = m.message_id)
    )
SELECT message_id, question_id, link_method FROM links;
"""

QUESTION_EXPORT = """
WITH engagement AS (
    SELECT l.question_id, COUNT(*) AS messages, COUNT(DISTINCT m.author_id) AS authors
    FROM feedback_links l JOIN feedback_messages m USING (message_id)
    GROUP BY l.question_id
)
SELECT q.*, COALESCE(e.messages, 0) AS linked_message_count,
    COALESCE(e.authors, 0) AS unique_respondent_count,
    r.reaction_count, r.thumbs_down_count, r.reactions_json
FROM questions q
LEFT JOIN engagement e ON e.question_id = q.message_id
LEFT JOIN question_reactions r ON r.message_id = q.message_id
ORDER BY q.created_at_utc, length(q.message_id), q.message_id
"""

MESSAGE_EXPORT = """
SELECT l.question_id, l.link_method, m.*
FROM feedback_messages m LEFT JOIN feedback_links l USING (message_id)
ORDER BY m.created_at_utc, length(m.message_id), m.message_id
"""


def question_row(message: discord.Message) -> tuple[str, ...] | None:
    if message.author.id not in BOT_IDS:
        return None
    for embed in message.embeds:
        title = embed.title or ""
        if not any(pattern in title.casefold() for pattern in TITLES):
            continue
        description = embed.description or ""
        question = next((line.strip() for line in description.splitlines() if line.strip()), "")
        if question:
            return (
                str(message.id),
                message.created_at.astimezone(UTC).isoformat(),
                str(message.author.id),
                message.author.name,
                question,
                title,
                description,
                embed.footer.text or "",
                f"https://discord.com/channels/{GUILD_ID}/{CHANNEL_ID}/{message.id}",
            )
    return None


def question_timestamp(identifier: str, timestamp: str) -> str:
    """Recover a missing legacy timestamp from the Discord message ID."""
    if timestamp.strip():
        return timestamp
    return discord.utils.snowflake_time(int(identifier)).isoformat()


def stage_inventory(db: sqlite3.Connection, path: Path) -> None:
    """Keep SQLite-only and CSV-only questions, and surface conflicting source rows."""
    if not path.exists():
        return
    with path.open(encoding="utf-8", newline="") as file, db:
        reader = csv.DictReader(file, strict=True)
        headers = reader.fieldnames or []
        if tuple(headers[:len(HEADERS)]) != HEADERS or len(set(headers)) != len(headers):
            raise ValueError("Unexpected question inventory headers in questions.csv.")
        for record in reader:
            row = tuple(record[field] for field in HEADERS)
            identifier = row[0]
            if (
                None in record or None in record.values()
                or not identifier.isascii() or not identifier.isdecimal()
                or not 19 <= len(identifier) <= 20 or identifier.startswith("0")
                or not FIRST_MESSAGE_ID <= int(identifier) < 2**64
            ):
                raise ValueError(f"Invalid questions.csv record ending on line {reader.line_num}.")
            existing = db.execute(
                "SELECT * FROM questions WHERE message_id = ? UNION ALL "
                "SELECT * FROM staged_questions WHERE message_id = ?", (identifier, identifier)
            ).fetchall()
            row = (identifier, question_timestamp(identifier, row[1]), *row[2:])
            existing = [
                (source[0], question_timestamp(source[0], source[1]), *source[2:])
                for source in existing
            ]
            if any(source != row for source in existing):
                raise ValueError(f"Conflicting source fields for question {identifier}.")
            if not existing:
                db.execute("INSERT INTO staged_questions VALUES (?,?,?,?,?,?,?,?,?)", row)


def reaction_data(message: discord.Message) -> tuple[int, int, str]:
    counts = {str(reaction.emoji): reaction.count for reaction in message.reactions}
    thumbs_down = sum(
        count for emoji, count in counts.items()
        if emoji.startswith("👎") and all(0x1F3FB <= ord(c) <= 0x1F3FF for c in emoji[1:])
    )
    return sum(counts.values()), thumbs_down, json.dumps(counts, ensure_ascii=False, sort_keys=True)


def stage_page(
    db: sqlite3.Connection,
    channel_id: int,
    messages: list[discord.Message],
) -> None:
    with db:
        for message in messages:
            if channel_id == CHANNEL_ID and (question := question_row(message)) is not None:
                db.execute("INSERT OR IGNORE INTO staged_questions VALUES (?,?,?,?,?,?,?,?,?)", question)
                db.execute(
                    "INSERT INTO staged_reactions VALUES (?,?,?,?)",
                    (str(message.id), *reaction_data(message)),
                )
            if (
                message.author.bot or message.webhook_id is not None or message.is_system()
                or message.type == discord.MessageType.thread_starter_message
            ):
                continue
            reference = message.reference
            if (
                reference is None
                or reference.type != discord.MessageReferenceType.default
                or reference.guild_id not in (None, GUILD_ID)
                or reference.message_id is None
                or reference.message_id >= message.id
            ):
                reference = None
            db.execute(
                "INSERT INTO staged_messages VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(message.id), str(channel_id), message.created_at.isoformat(),
                    message.edited_at.isoformat() if message.edited_at else None,
                    str(message.author.id),
                    str(reference.message_id) if reference else None,
                    str(reference.channel_id) if reference else None,
                    message.content, len(message.attachments),
                    reaction_data(message)[2], message.jump_url,
                ),
            )


async def collect(
    db: sqlite3.Connection, token: str, batch: int, interval: float
) -> None:
    stop = discord.Object(id=discord.utils.time_snowflake(datetime.now(UTC)))
    next_request = 0.0
    loop = asyncio.get_running_loop()

    async def scan(channel: discord.TextChannel | discord.Thread) -> None:
        nonlocal next_request
        cursor = FIRST_MESSAGE_ID - 1
        while True:
            delay = next_request - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            next_request = loop.time() + interval
            page = [
                message async for message in channel.history(
                    limit=batch, after=discord.Object(id=cursor), before=stop, oldest_first=True
                )
            ]
            if cursor == FIRST_MESSAGE_ID - 1 and channel.id == CHANNEL_ID:
                anchored = db.execute(
                    "SELECT 1 FROM questions WHERE message_id = ? UNION ALL "
                    "SELECT 1 FROM staged_questions WHERE message_id = ?",
                    (str(FIRST_MESSAGE_ID), str(FIRST_MESSAGE_ID)),
                ).fetchone()
                if (not page or page[0].id != FIRST_MESSAGE_ID) and not anchored:
                    raise ValueError("The starting message is missing from Discord and the inventory.")
                if not page:
                    raise ValueError("The historical channel returned no accessible messages.")
            if not page:
                return
            stage_page(db, channel.id, page)
            if len(page) < batch:
                return
            cursor = page[-1].id

    async with discord.Client(intents=discord.Intents.none()) as client:
        await client.login(token)
        flags = client.application.flags
        if not (flags.gateway_message_content or flags.gateway_message_content_limited):
            raise ValueError("Enable Message Content for the Discord application before exporting.")
        channel = await client.fetch_channel(CHANNEL_ID)
        if (
            not isinstance(channel, discord.TextChannel)
            or channel.id != CHANNEL_ID or channel.guild.id != GUILD_ID
        ):
            raise ValueError("Discord returned a different channel or server than expected.")

        await scan(channel)
        print("Finished scanning the historical channel. Scanning discussion threads.", flush=True)

        threads = {
            thread.id: thread
            for thread in await channel.guild.active_threads()
            if thread.parent_id == CHANNEL_ID and thread.type != discord.ChannelType.private_thread
        }
        async for thread in channel.archived_threads(limit=None):
            threads.setdefault(thread.id, thread)
        for index, thread in enumerate(threads.values(), start=1):
            try:
                await scan(thread)
            except (discord.NotFound, discord.Forbidden) as exc:
                raise ValueError(f"Could not read discussion thread {thread.id} ({exc.status}).") from exc
            if index % 50 == 0:
                print(f"Scanned {index} of {len(threads)} discussion threads.", flush=True)


def merge(db: sqlite3.Connection) -> None:
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO questions SELECT * FROM staged_questions")
        timestamp_updates = [
            (question_timestamp(identifier, timestamp), identifier)
            for identifier, timestamp in db.execute("SELECT message_id, created_at_utc FROM questions")
            if not timestamp.strip()
        ]
        db.executemany(
            "UPDATE questions SET created_at_utc = ? WHERE message_id = ?",
            timestamp_updates,
        )
        db.execute("INSERT OR REPLACE INTO question_reactions SELECT * FROM staged_reactions")
        db.execute("INSERT OR REPLACE INTO feedback_messages SELECT * FROM staged_messages")
        db.execute("DROP VIEW IF EXISTS feedback_links")
        db.execute(FEEDBACK_LINKS)


def spreadsheet_text(value: str) -> str:
    """Keep untrusted Discord message text from becoming a spreadsheet formula."""
    if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


def write_csv(db: sqlite3.Connection, path: Path, query: str, *, safe_content: bool) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            cursor = db.execute(query)
            headers = [column[0] for column in cursor.description]
            writer = csv.writer(file)
            writer.writerow(headers)
            if safe_content:
                content = headers.index("content")
                for row in cursor:
                    writer.writerow((*row[:content], spreadsheet_text(row[content]), *row[content + 1:]))
            else:
                writer.writerows(cursor)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run(args: argparse.Namespace, token: str) -> None:
    db_path = args.output_dir / "history.sqlite3"
    inventory = args.output_dir / "questions.csv"
    feedback = args.output_dir / "feedback.csv"
    lock_path = args.output_dir / ".feedback-export.lock"
    if args.output_dir.is_symlink():
        raise ValueError("Use an output directory that is not a symbolic link.")
    for path in (db_path, inventory, feedback, lock_path):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Expected a regular file at {path}.")
    args.output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock_path.open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Another feedback export is using this output directory.") from exc

        with closing(sqlite3.connect(db_path)) as db:
            db.executescript(SCHEMA + """
                CREATE TEMP TABLE staged_questions AS SELECT * FROM questions WHERE 0;
                CREATE UNIQUE INDEX staged_question_ids ON staged_questions(message_id);
                CREATE TEMP TABLE staged_messages AS SELECT * FROM feedback_messages WHERE 0;
                CREATE TEMP TABLE staged_reactions AS SELECT * FROM question_reactions WHERE 0;
            """)
            stage_inventory(db, inventory)
            if not args.export_only:
                asyncio.run(asyncio.wait_for(collect(db, token, args.batch, args.interval), args.timeout))
            merge(db)
            try:
                write_csv(db, inventory, QUESTION_EXPORT, safe_content=False)
                write_csv(db, feedback, MESSAGE_EXPORT, safe_content=True)
            except (OSError, sqlite3.Error, csv.Error) as exc:
                raise ValueError(
                    "SQLite was updated. CSV export failed. Run again with --export-only."
                ) from exc

            questions = db.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
            messages = db.execute("SELECT COUNT(*) FROM feedback_messages").fetchone()[0]
            print(f"Exported {questions} questions and {messages} user messages.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("qotd-data/history-export"))
    parser.add_argument("--batch", type=int, default=50, help="Messages per request (1–100)")
    parser.add_argument("--interval", type=float, default=1, help="Minimum seconds between history requests")
    parser.add_argument("--timeout", type=float, default=3600, help="Maximum seconds for Discord collection")
    parser.add_argument("--export-only", action="store_true", help="Refresh the CSV files without Discord")
    args = parser.parse_args()
    if not 1 <= args.batch <= 100 or any(
        not math.isfinite(value) or value <= 0 for value in (args.interval, args.timeout)
    ):
        parser.error("Use a batch of 1–100 and positive, finite timing values.")
    token = next(
        (
            os.environ[name].strip()
            for name in ("QOTD_TOKEN", "QOTD_BOT_PRODUCTION_TOKEN", "QOTD_BOT_DEVELOPMENT_TOKEN")
            if os.environ.get(name, "").strip()
        ),
        "",
    )
    if not token and not args.export_only:
        parser.error("Set QOTD_TOKEN, QOTD_BOT_PRODUCTION_TOKEN, or QOTD_BOT_DEVELOPMENT_TOKEN.")
    os.umask(0o077)
    try:
        run(args, token)
    except TimeoutError:
        parser.exit(1, "Discord collection timed out before merging feedback.\n")
    except (ValueError, OSError, csv.Error, sqlite3.Error) as exc:
        parser.exit(1, f"Export failed: {exc}\n")
    except discord.HTTPException as exc:
        parser.exit(1, f"Discord request failed (HTTP {exc.status}, code {exc.code}).\n")
    except discord.DiscordException as exc:
        parser.exit(1, f"Discord collection failed ({type(exc).__name__}).\n")
    except KeyboardInterrupt:
        parser.exit(130, "Export interrupted. Use --export-only to refresh CSVs from SQLite.\n")


if __name__ == "__main__":
    main()
