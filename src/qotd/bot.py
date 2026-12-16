"""Discord slash commands and gateway lifecycle."""

import asyncio
import io
import logging
from datetime import date
from pathlib import Path

import discord
from aiohttp import ClientError
from discord import app_commands

from .discord_io import MENTIONS, DiscordDelivery, scan_history
from .history import DEFAULT_TITLES, History, render_history
from .rules import (
    MAX_QUESTION_IMPORT_BYTES,
    MAX_TIMER_SECONDS,
    PAGE_SIZE,
    RuleError,
    allowed,
    page_number,
    question_import,
    snowflake,
)
from .runtime import cycle, repeat, report
from .service import Service, jump_url
from .store import Store

LOG = logging.getLogger(__name__)
COMMAND_SYNC_TIMEOUT = 45


def permitted(interaction: discord.Interaction, bot: "Bot", admin: bool = False) -> bool:
    guild = interaction.guild
    member = interaction.user
    if (
        guild is None
        or str(guild.id) not in bot.guild_ids
        or not isinstance(member, discord.Member)
    ):
        return False
    owner = member.id == guild.owner_id
    perms = member.guild_permissions
    if admin:
        return owner or perms.administrator
    return allowed(
        owner=owner,
        administrator=perms.administrator,
        manage_guild=perms.manage_guild,
        roles={str(role.id) for role in member.roles},
        allowed_roles=bot.service.catalog.roles(str(guild.id)),
    )


async def reply(interaction: discord.Interaction, text: str, *, private: bool = False) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=private, allowed_mentions=MENTIONS)
    else:
        await interaction.response.send_message(text, ephemeral=private, allowed_mentions=MENTIONS)


class QuestionList(discord.ui.View):
    def __init__(self, bot: "Bot", guild: str, deck: str, owner: int) -> None:
        super().__init__(timeout=60)
        self.bot, self.guild, self.deck, self.owner = bot, guild, deck, owner
        self.page = 0
        self.message: discord.InteractionMessage | None = None
        self.lock = asyncio.Lock()
        for label, delta in (("<<", -10), ("<", -1), (">", 1), (">>", 10)):
            button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary)
            button.callback = self.move(delta)
            self.add_item(button)

    def render(self, delta: int = 0) -> discord.Embed:
        catalog = self.bot.service.catalog
        deck = catalog.deck(self.guild, self.deck)
        total = catalog.db.execute(
            "SELECT count(*) FROM questions WHERE guild=? AND deck=?", (self.guild, self.deck)
        ).fetchone()[0]
        self.page, pages = page_number(self.page, total, delta)
        rows = catalog.question_page(self.guild, self.deck, self.page * PAGE_SIZE, PAGE_SIZE)
        embed = discord.Embed(title=f"Questions List · {deck['name']}")
        for row in rows:
            prompt = row["body"].replace("\n", " ")
            if len(prompt) > 240:
                prompt = prompt[:239] + "…"
            embed.add_field(
                name=f"#{row['display_id']} · {row['status']}",
                value=prompt,
                inline=False,
            )
        if not rows:
            embed.description = "No questions in this deck yet."
        embed.set_footer(text=f"Page {self.page + 1} of {pages} · {total} questions")
        for i, button in enumerate(self.children):
            button.disabled = self.page == (0 if i < 2 else pages - 1)
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner:
            await reply(
                interaction, "Only the user who opened this list can change pages.", private=True
            )
            return False
        if not permitted(interaction, self.bot):
            await reply(interaction, "You no longer have access to QOTD commands.", private=True)
            return False
        return True

    def move(self, delta: int):
        async def callback(interaction: discord.Interaction) -> None:
            async with self.lock:
                try:
                    embed = self.render(delta)
                except RuleError as exc:
                    await reply(interaction, str(exc), private=True)
                    return
                await interaction.response.edit_message(
                    embed=embed, view=self, allowed_mentions=MENTIONS
                )

        return callback

    async def on_error(self, interaction, error, item) -> None:
        report("question list", self.guild, error)
        if not interaction.response.is_done():
            await reply(interaction, "Could not update the question list.", private=True)

    async def refresh(self) -> None:
        async with self.lock:
            if self.message is not None and not self.is_finished():
                await self.message.edit(embed=self.render(), view=self, allowed_mentions=MENTIONS)

    async def on_timeout(self) -> None:
        self.bot.views.discard(self)
        async with self.lock:
            if self.message is not None:
                try:
                    await self.message.edit(view=None)
                except discord.NotFound:
                    pass
                except discord.HTTPException as exc:
                    report("expire list", self.guild, exc)


class Bot(discord.Client):
    def __init__(
        self,
        store: Store,
        guild_ids: tuple[str, ...],
        backup_dir: Path,
        *,
        sync: bool,
        message_content: bool,
        require_sync: bool = True,
    ) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        intents.message_content = message_content
        # Let discord.py consume available requests and wait for real bucket resets.
        super().__init__(intents=intents, allowed_mentions=MENTIONS)
        self.guild_ids = guild_ids
        self.sync_commands = sync
        self.require_sync = require_sync
        self.history_enabled = message_content
        self.delivery = DiscordDelivery(self)
        self.service = Service(store, self.delivery)
        self.history = History(self.service.catalog, backup_dir)
        self.tree = app_commands.CommandTree(self)
        self.jobs: list[asyncio.Task] = []
        self.views: set[QuestionList] = set()
        register(self)

    async def setup_hook(self) -> None:
        for guild_id in self.guild_ids:
            guild = discord.Object(id=int(guild_id))
            self.tree.copy_global_to(guild=guild)
            if self.sync_commands:
                await self._sync_guild_commands(guild)
        for guild in self.guild_ids:
            self.jobs.append(asyncio.create_task(self._run(guild, False, 1)))
            self.jobs.append(asyncio.create_task(self._run(guild, True, 900)))

    async def _sync_guild_commands(self, guild: discord.Object) -> None:
        # discord.py already bounds its HTTP retries. Cap the whole operation as well.
        deadline = asyncio.timeout(COMMAND_SYNC_TIMEOUT)
        try:
            async with deadline:
                commands = await self.tree.sync(guild=guild)
        except (discord.DiscordException, ClientError, OSError) as exc:
            LOG.error(
                "Slash command sync failed guild=%s error=%s status=%s code=%s",
                guild.id,
                type(exc).__name__,
                getattr(exc, "status", None),
                getattr(exc, "code", None),
            )
            # A cancelled discord.py request can leave its global rate-limit gate closed.
            if self.require_sync or deadline.expired():
                raise RuntimeError(f"Could not sync slash commands for guild {guild.id}.") from None
        else:
            LOG.info("Slash commands synced guild=%s count=%s", guild.id, len(commands))

    async def _run(self, guild: str, reconcile: bool, interval: int) -> None:
        await self.wait_until_ready()

        async def tick() -> None:
            if self.is_ready():
                await cycle(self.service, guild, reconcile=reconcile)

        await repeat(tick, interval)

    async def close(self) -> None:
        for view in self.views:
            view.stop()
        self.views.clear()
        for job in self.jobs:
            job.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)
        await super().close()


class StaffDenied(app_commands.CheckFailure):
    pass


class StaffGroup(app_commands.Group):
    def __init__(self, bot: Bot, **kwargs) -> None:
        super().__init__(**kwargs)
        self.bot = bot

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if permitted(interaction, self.bot):
            return True
        raise StaffDenied("You do not have permission to manage QOTD in this server.")


def register(bot: Bot) -> None:
    catalog = bot.service.catalog
    root = StaffGroup(bot, name="qotd", description="Manage Question of the Day", guild_only=True)
    questions = StaffGroup(bot, name="questions", description="Manage questions", parent=root)
    config = StaffGroup(bot, name="config", description="Configure QOTD", parent=root)
    history = StaffGroup(
        bot, name="history", description="Manage historical questions", parent=root
    )

    def scope(interaction: discord.Interaction, deck: str | None = None) -> tuple[str, str]:
        guild = str(interaction.guild_id)
        return guild, catalog.deck(guild, deck)["key"]

    @bot.tree.error
    async def error(interaction: discord.Interaction, exc: app_commands.AppCommandError) -> None:
        cause = getattr(exc, "original", exc)
        if isinstance(cause, (RuleError, StaffDenied)):
            text = str(cause)
        else:
            report("command", str(interaction.guild_id), cause)
            text = "QOTD could not complete that action. Check the queue or try again later."
        await reply(interaction, text, private=True)

    @root.command(name="pending", description="Inspect unfinished deliveries")
    async def pending(interaction: discord.Interaction) -> None:
        items = bot.service.pending(str(interaction.guild_id))
        lines = [
            f"#{p['id']} · {p['deck']} · {p['status']} · <#{p['channel']}>" for p in items[:20]
        ]
        if len(items) > 20:
            lines.append(f"… and {len(items) - 20} more")
        await reply(interaction, "\n".join(lines) or "No pending deliveries.", private=True)

    @root.command(
        name="resolve", description="Verify a missing delivery receipt or authorize a retry"
    )
    async def resolve(
        interaction: discord.Interaction,
        delivery_id: int,
        message_id: str = "",
        retry: bool = False,
    ) -> None:
        if not permitted(interaction, bot, admin=True):
            raise RuleError(
                "Only the server owner or an administrator can resolve uncertain sends."
            )
        if bool(message_id) == retry:
            raise RuleError(
                "Provide the verified starter message ID or explicitly set retry to true."
            )
        await interaction.response.defer(ephemeral=True, thinking=True)
        post = await bot.service.resolve(str(interaction.guild_id), delivery_id, message_id or None)
        await reply(interaction, f"Delivered: {jump_url(post)}", private=True)

    @root.command(name="discard", description="Release a failed delivery after checking Discord")
    async def discard(
        interaction: discord.Interaction,
        delivery_id: int,
        confirmed_absent: bool = False,
    ) -> None:
        if not permitted(interaction, bot, admin=True):
            raise RuleError(
                "Only the server owner or an administrator can discard pending deliveries."
            )
        if not confirmed_absent:
            raise RuleError(
                "Verify that no question or thread remains in Discord, then set confirmed_absent."
            )
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with asyncio.timeout(45):
            await bot.service.discard_pending(str(interaction.guild_id), delivery_id)
        await reply(
            interaction,
            "Discarded the delivery and returned the question to the queue.",
            private=True,
        )

    @questions.command(name="add", description="Append a question to a deck")
    async def add(
        interaction: discord.Interaction,
        question: str,
        deck: str | None = None,
        status: str = "ready",
    ) -> None:
        guild, key = scope(interaction, deck)
        row = catalog.add(guild, str(interaction.user.id), question, key, status)
        await reply(interaction, f"Added question #{row['display_id']} to `{key}`.")

    @questions.command(name="import_json", description="Append ready questions from a JSON file")
    @app_commands.describe(deck="The destination deck key", file="A UTF-8 JSON array of questions")
    async def import_json(
        interaction: discord.Interaction, deck: str, file: discord.Attachment
    ) -> None:
        guild, key = scope(interaction, deck)
        if not file.filename.lower().endswith(".json"):
            raise RuleError("Attach a .json file.")
        if file.size > MAX_QUESTION_IMPORT_BYTES:
            raise RuleError("The JSON attachment must be at most 1 MiB.")

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with asyncio.timeout(20):
                data = await file.read()
        except (discord.HTTPException, TimeoutError) as exc:
            raise RuleError(
                "Could not download the JSON attachment. Attach it and try again."
            ) from exc
        count = catalog.add_batch(guild, str(interaction.user.id), key, question_import(data))
        await reply(interaction, f"Appended {count} ready questions to `{key}`.", private=True)

    @questions.command(name="list", description="Browse questions in a deck")
    @app_commands.describe(deck="Deck key or display name. Omit for the active deck.")
    async def show_list(interaction: discord.Interaction, deck: str | None = None) -> None:
        guild = str(interaction.guild_id)
        key = catalog.deck(guild, deck, allow_name=True)["key"]
        view = QuestionList(bot, guild, key, interaction.user.id)
        await interaction.response.send_message(
            embed=view.render(), view=view, allowed_mentions=MENTIONS
        )
        view.message = await interaction.original_response()
        if not view.is_finished():
            bot.views.add(view)

    @questions.command(name="queue", description="Show the current slot and next ready question")
    async def queue(interaction: discord.Interaction, deck: str | None = None) -> None:
        guild, key = scope(interaction, deck)
        status, boundary, item = bot.service.queue(guild, key)
        timing = ""
        if boundary is not None:
            timing = f" · <t:{int(boundary.timestamp())}:F>"
        next_item = (
            f"Next ready: #{item['display_id']} · {item['body'][:300]}"
            if item
            else "No ready questions."
        )
        await reply(interaction, f"`{key}` · {status}{timing}.\n{next_item}")

    def change(interaction: discord.Interaction, identifier: int, deck: str | None, action: str):
        guild, key = scope(interaction, deck)
        result = catalog.change(guild, key, identifier, action)
        return guild, key, result

    @questions.command(
        name="next", description="Move a ready question to the front of the ready queue"
    )
    async def next_question(
        interaction: discord.Interaction, id: int, deck: str | None = None
    ) -> None:
        _, key, result = change(interaction, id, deck, "next")
        await reply(interaction, f"Question #{result} is next in `{key}`.")

    @questions.command(name="recover", description="Move a used question back to the ready queue")
    async def recover(interaction: discord.Interaction, id: int, deck: str | None = None) -> None:
        _, key, result = change(interaction, id, deck, "recover")
        await reply(interaction, f"Recovered question #{result} in `{key}`.")

    @questions.command(name="remove", description="Remove a mutable question from a deck")
    async def remove(interaction: discord.Interaction, id: int, deck: str | None = None) -> None:
        guild, key, _ = change(interaction, id, deck, "remove")
        await reply(interaction, f"Removed question #{id} from `{key}`.")
        for view in tuple(bot.views):
            if (view.guild, view.deck) == (guild, key):
                try:
                    await view.refresh()
                except (discord.HTTPException, RuleError) as exc:
                    report("refresh list", guild, exc)

    @questions.command(name="edit", description="Change the text and status of a mutable question")
    async def edit(
        interaction: discord.Interaction,
        id: int,
        question: str,
        status: str,
        deck: str | None = None,
    ) -> None:
        catalog.edit(*scope(interaction, deck), id, question, status)
        await reply(interaction, f"Updated question #{id}.")

    @questions.command(
        name="reorder", description="Move comma-separated question IDs to the front in order"
    )
    async def reorder(interaction: discord.Interaction, ids: str, deck: str | None = None) -> None:
        try:
            order = [int(part) for part in ids.split(",")]
        except ValueError as exc:
            raise RuleError("Use comma-separated question IDs.") from exc
        catalog.reorder(*scope(interaction, deck), order)
        await reply(interaction, "Updated question order.")

    @questions.command(
        name="reset", description="Reset deck usage and clear its publication records"
    )
    async def reset(
        interaction: discord.Interaction, deck: str | None = None, confirm: bool = False
    ) -> None:
        if not confirm:
            raise RuleError(
                "Set confirm to true to reset question usage and delete this deck's local post history."
            )
        changed, cleared, paused = catalog.reset(*scope(interaction, deck))
        suffix = " Automatic publishing is paused for the current slot." if paused else ""
        await reply(
            interaction,
            f"Reset {changed} questions and cleared {cleared} local post records.{suffix}",
        )

    @config.command(name="get", description="Show cadence, timer status, and configured decks")
    async def get_settings(interaction: discord.Interaction) -> None:
        guild, active = scope(interaction)
        schedule = catalog.schedule(guild)
        seconds = catalog.settings(guild)["cadence_seconds"]
        state = "Stopped."
        if schedule:
            now = bot.service.clock()
            waiting = schedule.slot(now) is None
            next_due = schedule.next_due(now)
            boundary = int(next_due.timestamp())
            label = "Timer set; first slot" if waiting else "Recurring; next slot"
            state = f"{label}: {next_due:%Y-%m-%d %H:%M:%S} UTC (<t:{boundary}:R>)."
        lines = [f"Cadence: every {seconds:,} s. Active deck: `{active}`.", state]
        for deck in catalog.decks(guild):
            target = f"<#{deck['channel']}>" if deck["channel"] else "no channel"
            line = f"`{deck['key']}` · {target}"
            if sum(len(line) + 1 for line in lines) + len(line) > 1900:
                lines.append("…")
                break
            lines.append(line)
        await reply(interaction, "\n".join(lines), private=True)

    @config.command(
        name="cadence", description="Set the interval between recurring questions in seconds"
    )
    async def set_cadence(
        interaction: discord.Interaction,
        seconds: app_commands.Range[int, 1, MAX_TIMER_SECONDS],
    ) -> None:
        catalog.set_cadence(str(interaction.guild_id), seconds)
        await reply(interaction, f"Cadence set to every {seconds:,} s.")

    @config.command(name="start", description="Start recurring questions using the saved cadence")
    @app_commands.describe(
        at_utc="First question in UTC+00:00: YYYY-MM-DD HH:MM[:SS]. Omit to wait one cadence interval."
    )
    async def start(
        interaction: discord.Interaction,
        at_utc: str | None = None,
    ) -> None:
        guild = str(interaction.guild_id)
        schedule = catalog.start(guild, at_utc)
        channel = catalog.deck(guild)["channel"]
        first = int(schedule.first_due.timestamp())
        await reply(
            interaction,
            f"First question due {schedule.first_due:%Y-%m-%d %H:%M:%S} UTC (<t:{first}:R>), "
            f"then every {schedule.cadence_seconds:,} s in <#{channel}>.",
        )

    @config.command(name="stop", description="Cancel the timer and stop new recurring deliveries")
    async def stop(interaction: discord.Interaction) -> None:
        catalog.stop(str(interaction.guild_id))
        await reply(interaction, "Recurring questions stopped.")

    @config.command(name="channel", description="Set the active deck's delivery channel")
    async def set_channel(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
        catalog.set_channel(str(interaction.guild_id), str(channel.id))
        await reply(interaction, f"QOTD will post in {channel.mention}.")

    @config.command(name="deck", description="Create or rename a deck")
    async def put_deck(interaction: discord.Interaction, deck: str, name: str) -> None:
        catalog.put_deck(str(interaction.guild_id), deck, name)
        await reply(interaction, f"Saved deck `{deck}`.")

    @config.command(name="activate", description="Select which deck to publish from")
    async def activate(interaction: discord.Interaction, deck: str) -> None:
        catalog.activate(str(interaction.guild_id), deck)
        await reply(interaction, f"Activated deck `{deck}`.")

    @config.command(name="remove_deck", description="Remove an inactive deck and its questions")
    async def remove_deck(
        interaction: discord.Interaction, deck: str, confirm: bool = False
    ) -> None:
        if not confirm:
            raise RuleError("Set confirm to true to remove the inactive deck and its questions.")
        catalog.remove_deck(str(interaction.guild_id), deck)
        await reply(interaction, f"Removed deck `{deck}`.")

    @config.command(name="role", description="Allow or disallow a server role to manage QOTD")
    async def role(interaction: discord.Interaction, role: discord.Role, grant: bool) -> None:
        if not permitted(interaction, bot, admin=True):
            raise RuleError("Only the server owner or an administrator can change QOTD roles.")
        if role.is_default():
            raise RuleError("Choose a staff role instead of @everyone.")
        catalog.set_role(str(interaction.guild_id), str(role.id), grant)
        await reply(interaction, "Updated QOTD role access.", private=True)

    def readable(interaction: discord.Interaction, channel: discord.TextChannel) -> bool:
        if channel.guild.id != interaction.guild_id or not isinstance(
            interaction.user, discord.Member
        ):
            return False
        perms = channel.permissions_for(interaction.user)
        return perms.view_channel and perms.read_message_history

    async def scan(interaction, channel, user_ids, start_date, title_patterns, *, require_author):
        if not bot.history_enabled:
            raise RuleError("History scanning requires Message Content enabled for this bot.")
        if not readable(interaction, channel):
            raise RuleError("You need access to read history in the source channel.")
        authors = {snowflake(value.strip()) for value in user_ids.split(",") if value.strip()}
        if require_author and not authors:
            raise RuleError("Provide at least one source author ID.")
        try:
            start = date.fromisoformat(start_date) if start_date else None
            if start is not None and (start.isoformat() != start_date or start.year == 1):
                raise ValueError
        except ValueError as exc:
            raise RuleError("Use YYYY-MM-DD for the start date.") from exc
        patterns = (
            tuple(value.strip() for value in title_patterns.split(",") if value.strip())
            or DEFAULT_TITLES
        )
        await interaction.response.defer(ephemeral=True, thinking=True)
        return await scan_history(channel, authors, start, patterns)

    @questions.command(
        name="import", description="Import historical questions as used after backing them up"
    )
    async def import_questions(
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        user_ids: str,
        deck: str | None = None,
        start_date: str = "",
        title_patterns: str = "",
    ) -> None:
        guild, key = scope(interaction, deck)
        scanned, records = await scan(
            interaction,
            channel,
            user_ids,
            start_date,
            title_patterns,
            require_author=True,
        )
        new, imported, duplicates, deleted, backup = bot.history.import_into(
            guild,
            key,
            str(interaction.user.id),
            records,
        )
        note = f" Backup: `{backup.name}`." if backup else ""
        await reply(
            interaction,
            f"Scanned {scanned}; matched {len(records)}; stored {new}; imported {imported}; "
            f"found {duplicates} deck matches and removed {deleted}.{note}",
            private=True,
        )

    @history.command(name="collect", description="Store matching embeds from a channel")
    async def collect(
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        user_ids: str = "",
        start_date: str = "",
        title_patterns: str = "",
    ) -> None:
        scanned, records = await scan(
            interaction,
            channel,
            user_ids,
            start_date,
            title_patterns,
            require_author=False,
        )
        new = bot.history.save(str(interaction.guild_id), records)
        await reply(
            interaction, f"Scanned {scanned}; matched {len(records)}; stored {new}.", private=True
        )

    def check_export(interaction: discord.Interaction) -> None:
        if not permitted(interaction, bot, admin=True):
            raise RuleError(
                "Only the server owner or an administrator can use server-wide collected history."
            )

    @history.command(name="export", description="Download stored historical questions")
    async def export(interaction: discord.Interaction) -> None:
        check_export(interaction)
        records = bot.history.records(str(interaction.guild_id))
        output = io.BytesIO(render_history(records).encode("utf-8"))
        if output.getbuffer().nbytes > 8_000_000:
            raise RuleError("This export is too large for a Discord attachment.")
        await interaction.response.send_message(
            file=discord.File(output, "qotd-history.txt"),
            ephemeral=True,
            allowed_mentions=MENTIONS,
        )

    @history.command(name="dedup", description="Remove mutable deck matches from collected history")
    async def dedup(interaction: discord.Interaction, deck: str | None = None) -> None:
        check_export(interaction)
        duplicates, deleted = bot.history.dedup(*scope(interaction, deck))
        await reply(interaction, f"Found {duplicates} matches and removed {deleted}.", private=True)

    bot.tree.add_command(root)
