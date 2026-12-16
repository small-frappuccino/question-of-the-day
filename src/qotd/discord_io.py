"""Discord delivery, message history and thread snapshots."""

import asyncio
import hashlib
from datetime import UTC, date, datetime, time, timedelta
from sqlite3 import Row

import discord

from .history import HISTORY_SCAN_LIMIT, Collected, HistoryMessage, extract
from .rules import MissingDiscord, RuleError, SendRejected

MENTIONS = discord.AllowedMentions.none()


def starter_embed(post: Row) -> discord.Embed:
    embed = discord.Embed(
        title="☆ question!! ☆",
        description=post["body"].lower(),
        colour=0xF48FB1,
    )
    embed.set_footer(
        text=f"Question ID {post['display_id']} from {post['deck_name']} -- "
        f"{post['remaining']} questions remaining"
    )
    return embed


class DiscordDelivery:
    def __init__(self, client: discord.Client) -> None:
        self.client = client

    async def text_channel(self, guild: str, channel_id: str) -> discord.TextChannel:
        channel = self.client.get_channel(int(channel_id))
        if channel is None:
            channel = await self.client.fetch_channel(int(channel_id))
        if not isinstance(channel, discord.TextChannel) or str(channel.guild.id) != guild:
            raise RuleError("Choose a text or announcement channel in this server.")
        return channel

    async def send_starter(self, post: Row) -> str:
        try:
            channel = await self.text_channel(post["guild"], post["channel"])
        except (discord.Forbidden, discord.NotFound, RuleError) as exc:
            raise SendRejected() from exc
        # discord.py enforces a supplied nonce on its HTTP retries. The nonce
        # deduplication window is short; the database hold covers later attempts.
        nonce = hashlib.blake2s(
            f"qotd/{post['guild']}/{post['id']}/{post['previous_at']}".encode(),
            digest_size=10,
        ).hexdigest()
        # The SDK may already have retried internally. A final HTTP rejection
        # does not establish that an earlier request failed before Discord committed.
        message = await channel.send(
            embed=starter_embed(post), allowed_mentions=MENTIONS, nonce=nonce
        )
        return str(message.id)

    async def verify_starter(self, post: Row, message: str) -> None:
        channel = await self.text_channel(post["guild"], post["channel"])
        original = await channel.fetch_message(int(message))
        expected = starter_embed(post)
        if original.author != self.client.user or not any(
            embed.title == expected.title
            and embed.description == expected.description
            and embed.footer.text == expected.footer.text
            for embed in original.embeds
        ):
            raise RuleError("The message does not match this bot's expected starter.")

    async def _thread(self, post: Row, identifier: str) -> discord.Thread:
        try:
            channel = await self.client.fetch_channel(int(identifier))
        except discord.NotFound as exc:
            raise MissingDiscord() from exc
        if (
            not isinstance(channel, discord.Thread)
            or str(channel.guild.id) != post["guild"]
            or str(channel.parent_id) != post["channel"]
        ):
            raise RuleError("Discord returned a thread outside the expected channel.")
        return channel

    async def ensure_thread(self, post: Row) -> str:
        starter = post["message"]
        # A thread created from a message shares the message's ID. We can find
        # the thread from the saved starter even if we lost the create response.
        try:
            return str((await self._thread(post, starter)).id)
        except MissingDiscord:
            pass
        channel = await self.text_channel(post["guild"], post["channel"])
        message = channel.get_partial_message(int(starter))
        try:
            thread = await message.create_thread(
                name="Question of the Day", auto_archive_duration=10080
            )
        except discord.HTTPException as exc:
            if exc.code != 160004:  # Thread already exists for this message.
                raise
            thread = await self._thread(post, starter)
        return str(thread.id)

    async def keep_thread_open(self, post: Row) -> None:
        thread = await self._thread(post, post["thread"])
        if thread.archived or thread.locked:
            try:
                await thread.edit(archived=False, locked=False)
            except discord.NotFound as exc:
                raise MissingDiscord() from exc

    async def snapshot_page(self, post: Row) -> list[dict]:
        thread = await self._thread(post, post["thread"])
        after = discord.Object(id=int(post["archive_cursor"])) if post["archive_cursor"] else None
        before = datetime.fromisoformat(post["archive_cutoff"])
        try:
            return [
                {
                    "id": str(message.id),
                    "author": str(message.author.id),
                    "author_name": message.author.display_name,
                    "author_is_bot": message.author.bot,
                    "created_at": message.created_at.isoformat(),
                    "content": message.content,
                    "embeds": [embed.to_dict() for embed in message.embeds],
                    "attachments": [attachment.to_dict() for attachment in message.attachments],
                }
                async for message in thread.history(
                    limit=100, oldest_first=True, after=after, before=before
                )
            ]
        except discord.NotFound as exc:
            raise MissingDiscord() from exc


async def scan_history(
    channel: discord.TextChannel,
    authors: set[str],
    start: date | None,
    patterns: tuple[str, ...],
) -> tuple[int, list[Collected]]:
    results = []
    scanned = 0
    # The exclusive REST cursor is one millisecond earlier, so midnight is included.
    after = datetime.combine(start, time.min, UTC) - timedelta(milliseconds=1) if start else None
    async with asyncio.timeout(120):
        async for message in channel.history(
            limit=HISTORY_SCAN_LIMIT + 1,
            after=after,
            oldest_first=False,
        ):
            scanned += 1
            if scanned > HISTORY_SCAN_LIMIT:
                raise RuleError("Too much history. Set a later start date and try again.")
            match = extract(
                HistoryMessage(
                    str(message.id),
                    str(message.author.id),
                    message.created_at,
                    tuple((embed.title or "", embed.description or "") for embed in message.embeds),
                ),
                str(channel.id),
                authors,
                start,
                patterns,
            )
            if match:
                results.append(match)
    return scanned, results
