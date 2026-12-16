import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from qotd.runtime import cycle, repeat


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_error_isolated_by_guild_and_logged_without_content(self):
        service = SimpleNamespace(publish=AsyncMock(side_effect=[OSError("private prompt"), None]))
        with self.assertLogs("qotd", "WARNING") as logs:
            await cycle(service, "1", reconcile=False)
            await cycle(service, "2", reconcile=False)
        self.assertEqual(
            [call.args for call in service.publish.await_args_list],
            [
                ("1",),
                ("2",),
            ],
        )
        self.assertIn("guild=1", str(logs.output))
        self.assertNotIn("private prompt", str(logs.output))

    async def test_waiting_guild_keeps_its_receipt_and_other_worker_progresses(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        finished = []

        async def publish(guild):
            if guild == "1":
                entered.set()
                await release.wait()
            finished.append(guild)

        service = SimpleNamespace(publish=publish)
        async with asyncio.timeout(1), asyncio.TaskGroup() as group:
            group.create_task(cycle(service, "1", reconcile=False))
            await entered.wait()
            await cycle(service, "2", reconcile=False)
            self.assertEqual(finished, ["2"])
            release.set()
        self.assertEqual(finished, ["2", "1"])

    async def test_reconcile_visits_only_configured_guilds(self):
        service = SimpleNamespace(reconcile=AsyncMock())
        await cycle(service, "2", reconcile=True)
        await cycle(service, "3", reconcile=True)
        self.assertEqual([call.args[0] for call in service.reconcile.await_args_list], ["2", "3"])

    async def test_periodic_loop_runs_immediately_then_waits_and_propagates_cancel(self):
        steps = []

        async def work():
            steps.append("cycle")

        async def sleep(seconds):
            steps.append(seconds)
            if len(steps) == 4:
                raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await repeat(work, 900, sleep)
        self.assertEqual(steps, ["cycle", 900, "cycle", 900])
