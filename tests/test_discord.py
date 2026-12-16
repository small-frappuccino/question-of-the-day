import asyncio
import json
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord import app_commands

from qotd.bot import Bot, QuestionList, StaffDenied, permitted
from qotd.discord_io import DiscordDelivery, scan_history, starter_embed
from qotd.rules import MissingDiscord, RuleError, SendRejected
from qotd.store import Store

POST = {
    "id": 19,
    "guild": "1",
    "channel": "50",
    "display_id": 3,
    "body": "WHAT NEXT?",
    "deck_name": "General",
    "remaining": 4,
    "previous_at": "2026-11-12T12:00:00+00:00",
    "message": "90",
    "thread": "90",
    "archive_cursor": "100",
    "archive_cutoff": "2026-11-13T12:00:00+00:00",
}


def discord_error(cls, status, code):
    return cls(
        SimpleNamespace(status=status, reason="fixture"), {"code": code, "message": "fixture"}
    )


def interaction(owner=70, guild="1", *, admin=False, manager=False, roles=()):
    member = MagicMock(spec=discord.Member)
    member.id = owner
    member.roles = [SimpleNamespace(id=role) for role in roles]
    member.guild_permissions = discord.Permissions(administrator=admin, manage_guild=manager)
    response = SimpleNamespace(
        send_message=AsyncMock(),
        is_done=lambda: False,
        edit_message=AsyncMock(),
        defer=AsyncMock(),
    )
    return SimpleNamespace(
        guild=SimpleNamespace(id=int(guild), owner_id=71) if guild else None,
        guild_id=int(guild) if guild else None,
        user=member,
        response=response,
    )


class InteractionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.bot = Bot(self.store, ("1",), Path("/unused"), sync=False, message_content=False)
        self.addAsyncCleanup(self.bot.close)

    async def test_every_leaf_requires_scope_and_permissions(self):
        leaves = [
            cmd for cmd in self.bot.tree.walk_commands() if isinstance(cmd, app_commands.Command)
        ]
        self.assertGreaterEqual(len(leaves), 20)
        self.bot.service.catalog.set_role("1", "8", True)
        for cmd in leaves:
            with self.subTest(command=cmd.qualified_name):
                for denied in [
                    interaction(),
                    interaction(admin=True, guild="2"),
                    interaction(guild=None),
                ]:
                    with self.assertRaises(StaffDenied):
                        await cmd._check_can_run(denied)
                self.assertTrue(await cmd._check_can_run(interaction(71)))
                self.assertTrue(await cmd._check_can_run(interaction(manager=True)))
                self.assertTrue(await cmd._check_can_run(interaction(roles=(8,))))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM guilds").fetchone()[0], 1)

    async def test_thread_route_uses_remaining_requests_and_honors_429_retry_after(self):
        http = self.bot.http
        session = MagicMock()

        def response(status, data, remaining):
            context = MagicMock()
            context.__aenter__.return_value = SimpleNamespace(
                status=status,
                reason="fixture",
                text=AsyncMock(return_value=json.dumps(data)),
                headers={
                    "content-type": "application/json",
                    "Via": "fixture",
                    "X-Ratelimit-Bucket": "threads",
                    "X-Ratelimit-Limit": "5",
                    "X-Ratelimit-Remaining": str(remaining),
                    "X-Ratelimit-Reset-After": "600",
                },
            )
            return context

        session.request.side_effect = [
            response(201, {"id": "100"}, 4),
            response(429, {"global": True, "retry_after": 90}, 4),
            response(201, {"id": "101"}, 3),
        ]
        gate = asyncio.Event()
        gate.set()

        async def cooldown(seconds):
            self.assertEqual(seconds, 90)
            self.assertFalse(gate.is_set())

        with (
            patch.object(http, "_HTTPClient__session", session),
            patch.object(http, "_global_over", gate),
            patch(
                "discord.http.asyncio.sleep", new_callable=AsyncMock, side_effect=cooldown
            ) as sleep,
            self.assertLogs("discord.http", level="WARNING"),
        ):
            for message in (100, 101):
                thread = await http.start_thread_with_message(
                    50, message, name="Question of the Day", auto_archive_duration=10080
                )
                self.assertEqual(thread["id"], str(message))
        self.assertTrue(gate.is_set())
        sleep.assert_awaited_once_with(90)
        self.assertEqual(
            [call.args[1].split("/messages/")[1] for call in session.request.call_args_list],
            ["100/threads", "101/threads", "101/threads"],
        )

    async def test_import_json_appends_ready_questions_to_explicit_deck(self):
        root = self.bot.tree.get_command("qotd")
        command = root.get_command("questions").get_command("import_json")
        params = [(p.name, p.type, p.required) for p in command.parameters]
        self.assertEqual(
            params,
            [
                ("deck", discord.AppCommandOptionType.string, True),
                ("file", discord.AppCommandOptionType.attachment, True),
            ],
        )

        catalog = self.bot.service.catalog
        catalog.set_channel("1", "50")
        plan = catalog.start("1")
        catalog.put_deck("1", "revised", "Revised")
        original = catalog.add("1", "71", "Existing draft", "revised", "draft")
        ctx = interaction(71)
        ctx.response.is_done = lambda: True
        ctx.followup = SimpleNamespace(send=AsyncMock())
        data = '["First question?", "¿Second question?"]'.encode("utf-8")
        file = SimpleNamespace(
            filename="revised.json", size=len(data), read=AsyncMock(return_value=data)
        )

        self.assertTrue(await command._check_can_run(ctx))
        await command.callback(ctx, "revised", file)
        file.read.assert_awaited_once_with()
        ctx.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertEqual(
            ctx.followup.send.call_args.args[0], "Appended 2 ready questions to `revised`."
        )
        rows = catalog.questions("1", "revised")
        self.assertEqual(rows[0]["id"], original["id"])
        self.assertEqual(
            [(r["body"], r["status"]) for r in rows],
            [
                ("Existing draft", "draft"),
                ("First question?", "ready"),
                ("¿Second question?", "ready"),
            ],
        )
        self.assertEqual(catalog.deck("1")["key"], "default")
        self.assertEqual(catalog.schedule("1"), plan)
        self.assertEqual(catalog.questions("1", "default"), [])

    async def test_list_accepts_the_deck_display_name_and_preserves_key_lookup(self):
        command = self.bot.tree.get_command("qotd").get_command("questions").get_command("list")
        catalog = self.bot.service.catalog
        catalog.put_deck("1", "questions", "Question of the Day")
        catalog.put_deck("1", "other", "questions")
        catalog.add("1", "71", "Which game?", "questions")
        catalog.activate("1", "questions")
        for deck in ("Question of the Day", "  question of the day ", "questions", None):
            with self.subTest(deck=deck):
                ctx = interaction(71)
                ctx.original_response = AsyncMock()
                await command.callback(ctx, deck)
                embed = ctx.response.send_message.call_args.kwargs["embed"]
                self.assertEqual(embed.fields[0].value, "Which game?")
        with self.assertRaisesRegex(RuleError, "Deck not found"):
            await command.callback(interaction(71), "Not a deck")

    async def test_invalid_json_import_leaves_deck_unchanged(self):
        command = (
            self.bot.tree.get_command("qotd").get_command("questions").get_command("import_json")
        )
        catalog = self.bot.service.catalog
        original = catalog.add("1", "71", "Existing question")
        cases = (
            ("other.txt", b'["Valid"]', r"\.json", False),
            ("large.json", b" " * (1024 * 1024 + 1), "1 MiB", False),
            ("revised.json", b'["Valid",', "valid UTF-8 JSON", True),
            ("revised.json", bytes([255]), "valid UTF-8 JSON", True),
            ("revised.json", b'{"questions": ["Valid"]}', "array", True),
            ("revised.json", b"[]", "1–500", True),
            ("revised.json", b'["Valid", false]', "#2 must be a string", True),
            ("revised.json", b'["Valid", " "]', "#2: Question text is required", True),
            ("revised.json", rb'["Valid", "\ud800"]', "#2 contains invalid Unicode", True),
        )
        for filename, data, error, read_called in cases:
            with self.subTest(filename=filename, error=error):
                file = SimpleNamespace(
                    filename=filename, size=len(data), read=AsyncMock(return_value=data)
                )
                with self.assertRaisesRegex(RuleError, error):
                    await command.callback(interaction(71), "default", file)
                self.assertEqual(file.read.await_count, int(read_called))
                self.assertEqual([row["id"] for row in catalog.questions("1")], [original["id"]])

        file = SimpleNamespace(
            filename="revised.json", size=9, read=AsyncMock(side_effect=TimeoutError)
        )
        with self.assertRaisesRegex(RuleError, "Deck not found"):
            await command.callback(interaction(71), "missing", file)
        file.read.assert_not_awaited()
        with self.assertRaisesRegex(RuleError, "Could not download"):
            await command.callback(interaction(71), "default", file)
        self.assertEqual([row["id"] for row in catalog.questions("1")], [original["id"]])

    async def test_only_timed_start_command_arms_recurring_delivery(self):
        root = self.bot.tree.get_command("qotd")
        config = root.get_command("config")
        self.assertIsNone(root.get_command("publish"))
        self.assertIsNone(config.get_command("enabled"))
        self.assertIsNone(config.get_command("schedule"))
        start = config.get_command("start")
        (param,) = start.parameters
        self.assertEqual(
            (param.name, param.type, param.required, param.min_value, param.max_value),
            ("at_utc", discord.AppCommandOptionType.string, False, None, None),
        )

        guild = "1"
        self.bot.service.catalog.set_channel(guild, "50")
        cadence = config.get_command("cadence")
        (param,) = cadence.parameters
        self.assertEqual(
            (param.name, param.type, param.required, param.min_value, param.max_value),
            ("seconds", discord.AppCommandOptionType.integer, True, 1, 31536000),
        )
        await cadence.callback(interaction(71), 40)
        self.assertIsNone(self.bot.service.catalog.schedule(guild))
        now = datetime(2026, 11, 24, 12, tzinfo=UTC)
        self.bot.service.catalog.clock = lambda: now
        for args, delay in [((), 40), (("2026-11-24 12:00:03",), 3), (("2026-11-24T12:00Z",), 0)]:
            with self.subTest(args=args):
                ctx = interaction(71)
                await start.callback(ctx, *args)
                plan = self.bot.service.catalog.schedule(guild)
                self.assertEqual(plan.first_due, now + timedelta(seconds=delay))
                self.assertEqual(
                    plan.next_due(plan.first_due), plan.first_due + timedelta(seconds=40)
                )
                confirmation = ctx.response.send_message.call_args.args[0]
                self.assertIn(
                    f"First question due {plan.first_due:%Y-%m-%d %H:%M:%S} UTC", confirmation
                )
                self.assertIn("then every 40 s in <#50>", confirmation)
                await config.get_command("stop").callback(interaction(71))
                self.assertIsNone(self.bot.service.catalog.schedule(guild))

    async def test_allowed_role_cannot_change_role_or_resolve_uncertain_send(self):
        self.bot.service.catalog.set_role("1", "8", True)
        staff = interaction(roles=(8,))
        self.assertTrue(permitted(staff, self.bot))
        root = self.bot.tree.get_command("qotd")
        with self.assertRaisesRegex(RuleError, "administrator"):
            await (
                root.get_command("config")
                .get_command("role")
                .callback(
                    staff,
                    SimpleNamespace(id=99),
                    True,
                )
            )
        with self.assertRaisesRegex(RuleError, "administrator"):
            await root.get_command("resolve").callback(staff, 1, retry=True)
        staff.response.defer.assert_not_awaited()
        self.assertEqual(self.bot.service.catalog.roles("1"), {"8"})

    async def test_denials_and_errors_are_private_without_payload_leaks(self):
        denied = interaction()
        await self.bot.tree.on_error(denied, StaffDenied("Permission denied"))
        denied.response.send_message.assert_awaited_once()
        self.assertEqual(denied.response.send_message.call_args.args[0], "Permission denied")
        self.assertTrue(denied.response.send_message.call_args.kwargs["ephemeral"])
        failure = interaction()
        with self.assertLogs("qotd", "WARNING") as logs:
            await self.bot.tree.on_error(failure, app_commands.AppCommandError("SECRET PAYLOAD"))
        self.assertNotIn("SECRET", str(logs.output))
        self.assertNotIn("SECRET", str(failure.response.send_message.call_args))

    async def test_owner_only_view_reloads_live_catalog_and_clamps_page(self):
        catalog = self.bot.service.catalog
        catalog.add_batch("1", "71", "default", [f"Question {i}" for i in range(11)])
        view = QuestionList(self.bot, "1", "default", 71)
        initial = view.render()
        self.assertEqual(initial.title, "Questions List · Default")
        self.assertEqual(len(initial.fields), 10)
        not_owner = interaction(admin=True)
        self.assertFalse(await view.interaction_check(not_owner))
        self.assertTrue(not_owner.response.send_message.call_args.kwargs["ephemeral"])
        own = interaction(71)
        self.assertTrue(await view.interaction_check(own))
        await view.children[2].callback(own)
        self.assertEqual(view.page, 1)
        catalog.change("1", "default", 11, "remove")
        view.message = SimpleNamespace(edit=AsyncMock())
        await view.refresh()
        self.assertEqual(view.page, 0)
        self.assertEqual(len(view.message.edit.call_args.kwargs["embed"].fields), 10)
        self.assertTrue(all(button.disabled for button in view.children))

    async def test_idle_expiry_removes_buttons_and_view_registration(self):
        self.bot.service.catalog.ensure("1")
        view = QuestionList(self.bot, "1", "default", 71)
        view.message = SimpleNamespace(edit=AsyncMock())
        self.bot.views.add(view)
        self.assertEqual(view.timeout, 60)
        await view.on_timeout()
        view.message.edit.assert_awaited_once_with(view=None)
        self.assertNotIn(view, self.bot.views)

    async def test_setup_registers_only_configured_guild_and_close_cancels_tasks(self):
        self.bot.sync_commands = True
        with patch.object(self.bot.tree, "sync", new_callable=AsyncMock, return_value=[]) as sync:
            await self.bot.setup_hook()
            self.assertEqual(sync.await_args.kwargs["guild"].id, 1)
            self.assertEqual(len(self.bot.jobs), 2)
            await self.bot.close()
        self.assertTrue(all(job.cancelled() for job in self.bot.jobs))

    async def test_startup_sync_sends_the_same_guild_payload_on_restart(self):
        async def overwrite(application_id, guild_id, *, payload):
            return [dict(command, id="80", application_id=application_id) for command in payload]

        sync = AsyncMock(side_effect=overwrite)
        for _ in range(2):
            bot = Bot(
                self.store,
                ("1", "2"),
                Path("/unused"),
                sync=True,
                message_content=False,
                require_sync=False,
            )
            bot._connection.application_id = 90
            async with bot:
                with patch.object(bot.http, "bulk_upsert_guild_commands", sync):
                    with self.assertLogs("qotd.bot", level="INFO") as logs:
                        await bot.setup_hook()
                self.assertEqual(len(logs.records), 2)
                self.assertTrue(all("count=1" in line for line in logs.output))

        self.assertEqual([call.args for call in sync.await_args_list], [(90, 1), (90, 2)] * 2)
        first, second, restart_first, restart_second = sync.await_args_list
        self.assertEqual(first, restart_first)
        self.assertEqual(second, restart_second)
        [root] = first.kwargs["payload"]
        self.assertEqual(root["name"], "qotd")
        questions = next(option for option in root["options"] if option["name"] == "questions")
        entry = next(option for option in questions["options"] if option["name"] == "import_json")
        self.assertEqual(
            [(option["name"], option["type"], option["required"]) for option in entry["options"]],
            [("deck", 3, True), ("file", 11, True)],
        )

    async def test_normal_start_continues_after_one_guild_rejects_sync(self):
        self.bot.guild_ids = ("1", "2")
        self.bot.sync_commands = True
        self.bot.require_sync = False
        failure = discord_error(discord.Forbidden, 403, 50001)
        sync = AsyncMock(side_effect=[failure, []])
        with patch.object(self.bot.tree, "sync", sync):
            with self.assertLogs("qotd.bot", level="ERROR") as logs:
                await self.bot.setup_hook()
        self.assertEqual([call.kwargs["guild"].id for call in sync.await_args_list], [1, 2])
        self.assertIn("guild=1 error=Forbidden status=403 code=50001", logs.output[0])
        self.assertNotIn("fixture", logs.output[0])
        self.assertEqual(len(self.bot.jobs), 4)

    async def test_manual_sync_rejection_stops_startup(self):
        self.bot.sync_commands = True
        sync = AsyncMock(side_effect=discord_error(discord.Forbidden, 403, 50001))
        with patch.object(self.bot.tree, "sync", sync):
            with self.assertLogs("qotd.bot", level="ERROR"):
                with self.assertRaisesRegex(RuntimeError, "Could not sync slash commands"):
                    await self.bot.setup_hook()
        sync.assert_awaited_once()
        self.assertEqual(self.bot.jobs, [])

    async def test_sync_deadline_cancels_request_and_stops_startup(self):
        self.bot.sync_commands = True
        self.bot.require_sync = False

        async def stall(*, guild):
            await asyncio.Event().wait()

        sync = AsyncMock(side_effect=stall)
        with patch.object(self.bot.tree, "sync", sync), patch("qotd.bot.COMMAND_SYNC_TIMEOUT", 0):
            with self.assertLogs("qotd.bot", level="ERROR") as logs:
                with self.assertRaisesRegex(RuntimeError, "Could not sync slash commands"):
                    await self.bot.setup_hook()
        self.assertIn("guild=1 error=TimeoutError", logs.output[0])
        sync.assert_awaited_once()
        self.assertEqual(self.bot.jobs, [])

    async def test_history_command_requires_read_permission_and_intent_before_defer(self):
        root = self.bot.tree.get_command("qotd")
        callback = root.get_command("history").get_command("collect").callback
        staff = interaction(71)
        channel = MagicMock(spec=discord.TextChannel)
        channel.guild = staff.guild
        with self.assertRaisesRegex(RuleError, "Message Content"):
            await callback(staff, channel)
        self.bot.history_enabled = True
        channel.permissions_for.return_value = discord.Permissions(read_message_history=True)
        with self.assertRaisesRegex(RuleError, "need access"):
            await callback(staff, channel)
        staff.response.defer.assert_not_awaited()


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.guild = SimpleNamespace(id=1)
        self.channel.send = AsyncMock(return_value=SimpleNamespace(id=90))
        self.client = SimpleNamespace(
            user=SimpleNamespace(id=23),
            get_channel=lambda _: self.channel,
            fetch_channel=AsyncMock(),
        )
        self.delivery = DiscordDelivery(self.client)

    async def test_starter_payload_and_retry_nonce(self):
        self.assertEqual(await self.delivery.send_starter(POST), "90")
        kwargs = self.channel.send.call_args.kwargs
        self.assertEqual(kwargs["embed"].description, "what next?")
        self.assertEqual(kwargs["embed"].colour.value, 0xF48FB1)
        self.assertEqual(
            kwargs["embed"].footer.text, "Question ID 3 from General -- 4 questions remaining"
        )
        self.assertEqual(kwargs["allowed_mentions"].to_dict()["parse"], [])
        self.assertLessEqual(len(kwargs["nonce"]), 25)
        await self.delivery.send_starter(POST)
        self.assertEqual(self.channel.send.call_args.kwargs["nonce"], kwargs["nonce"])
        await self.delivery.send_starter(POST | {"id": 20})
        self.assertNotEqual(self.channel.send.call_args.kwargs["nonce"], kwargs["nonce"])

    async def test_preflight_rejection_is_safe_but_http_send_errors_are_uncertain(self):
        self.channel.guild.id = 2
        with self.assertRaises(SendRejected):
            await self.delivery.send_starter(POST)
        self.channel.send.assert_not_awaited()
        self.channel.guild.id = 1
        for error in (
            discord_error(discord.Forbidden, 403, 50013),
            discord_error(discord.DiscordServerError, 502, 0),
        ):
            self.channel.send.side_effect = error
            with self.assertRaises(type(error)):
                await self.delivery.send_starter(POST)

    async def test_thread_reused_or_created_from_starter(self):
        thread = MagicMock(spec=discord.Thread)
        thread.id, thread.guild, thread.parent_id = 90, self.channel.guild, 50
        self.client.fetch_channel.return_value = thread
        self.assertEqual(await self.delivery.ensure_thread(POST), "90")
        self.channel.get_partial_message.assert_not_called()
        self.client.fetch_channel.side_effect = discord_error(discord.NotFound, 404, 10003)
        message = SimpleNamespace(create_thread=AsyncMock(return_value=thread))
        self.channel.get_partial_message.return_value = message
        self.assertEqual(await self.delivery.ensure_thread(POST), "90")
        self.channel.get_partial_message.assert_called_once_with(90)
        message.create_thread.assert_awaited_once_with(
            name="Question of the Day", auto_archive_duration=10080
        )

    async def test_thread_creation_conflict_recovers_by_id(self):
        thread = MagicMock(spec=discord.Thread)
        thread.id, thread.guild, thread.parent_id = 90, self.channel.guild, 50
        self.client.fetch_channel.side_effect = [
            discord_error(discord.NotFound, 404, 10003),
            thread,
        ]
        self.channel.get_partial_message.return_value = SimpleNamespace(
            create_thread=AsyncMock(side_effect=discord_error(discord.HTTPException, 400, 160004))
        )
        self.assertEqual(await self.delivery.ensure_thread(POST), "90")

    async def test_recovery_message_must_match_bot_author_channel_and_embed(self):
        original = SimpleNamespace(author=self.client.user, embeds=[starter_embed(POST)])
        self.channel.fetch_message = AsyncMock(return_value=original)
        await self.delivery.verify_starter(POST, "90")
        self.channel.fetch_message.assert_awaited_once_with(90)
        original.author = SimpleNamespace(id=100)
        with self.assertRaisesRegex(RuleError, "does not match"):
            await self.delivery.verify_starter(POST, "90")
        self.channel.guild.id = 2
        with self.assertRaisesRegex(RuleError, "this server"):
            await self.delivery.verify_starter(POST, "90")

    async def test_open_thread_is_not_edited_and_missing_is_reported(self):
        thread = MagicMock(spec=discord.Thread)
        thread.id, thread.guild, thread.parent_id = 90, self.channel.guild, 50
        thread.archived, thread.locked = False, False
        thread.edit = AsyncMock()
        self.client.fetch_channel.return_value = thread
        await self.delivery.keep_thread_open(POST)
        thread.edit.assert_not_awaited()
        thread.locked = True
        await self.delivery.keep_thread_open(POST)
        thread.edit.assert_awaited_once_with(archived=False, locked=False)
        self.client.fetch_channel.side_effect = discord_error(discord.NotFound, 404, 10003)
        with self.assertRaises(MissingDiscord):
            await self.delivery.keep_thread_open(POST)

    async def test_snapshot_uses_persisted_cursor_and_cutoff(self):
        thread = MagicMock(spec=discord.Thread)
        thread.id, thread.guild, thread.parent_id = 90, self.channel.guild, 50
        self.client.fetch_channel.return_value = thread

        async def history(**kwargs):
            self.assertEqual(kwargs["after"].id, 100)
            self.assertEqual(kwargs["before"].isoformat(), POST["archive_cutoff"])
            self.assertEqual(kwargs["limit"], 100)
            self.assertTrue(kwargs["oldest_first"])
            yield SimpleNamespace(
                id=101,
                author=SimpleNamespace(id=77, display_name="Example", bot=False),
                created_at=datetime(2026, 11, 11, tzinfo=UTC),
                content="my answer",
                embeds=[discord.Embed(title="Example")],
                attachments=[],
            )

        thread.history = history
        (record,) = await self.delivery.snapshot_page(POST)
        self.assertEqual(
            (record["id"], record["author_name"], record["content"]),
            ("101", "Example", "my answer"),
        )
        self.assertEqual(record["embeds"][0]["title"], "Example")

    async def test_history_cap_reports_error_instead_of_partial_import(self):
        async def iterator(**kwargs):
            self.assertEqual(kwargs["limit"], 3)
            for i in range(3):
                yield SimpleNamespace(
                    id=i + 1,
                    author=SimpleNamespace(id=7),
                    created_at=datetime(2026, 11, 11, tzinfo=UTC),
                    embeds=[discord.Embed(title="Question!!", description="Example")],
                )
                await asyncio.sleep(0)

        self.channel.id = 50
        self.channel.history = iterator
        with patch("qotd.discord_io.HISTORY_SCAN_LIMIT", 2):
            with self.assertRaisesRegex(RuleError, "Too much history"):
                await scan_history(self.channel, set(), None, ("question!!",))
