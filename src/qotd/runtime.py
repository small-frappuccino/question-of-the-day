"""Periodic operation, separated from the gateway for deterministic testing."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from .service import Service

LOG = logging.getLogger("qotd")


def report(operation: str, guild: str, exc: Exception, post: int | None = None) -> None:
    # Exception details can include a Discord payload or question text.
    LOG.warning("%s guild=%s post=%s error=%s", operation, guild, post, type(exc).__name__)


async def cycle(
    service: Service,
    guild: str,
    *,
    reconcile: bool,
) -> None:
    # Each guild has independent workers. Cancelling an SDK call mid-cooldown
    # can lose a successful send receipt or leave its global rate-limit gate closed.
    try:
        if reconcile:
            await service.reconcile(
                guild, lambda post, exc: report("reconcile post", guild, exc, post)
            )
        else:
            await service.publish(guild)
    except Exception as exc:
        report("reconcile" if reconcile else "schedule", guild, exc)


async def repeat(
    operation: Callable[[], Awaitable[None]],
    seconds: int,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    while True:
        await operation()
        await sleep(seconds)
