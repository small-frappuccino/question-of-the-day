"""Standalone QOTD process entry point."""

import argparse
import logging
import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path

from .bot import Bot
from .rules import RuleError, snowflake
from .store import Store


def guild_list(raw: str) -> tuple[str, ...]:
    values = tuple(snowflake(item.strip()) for item in raw.split(","))
    if len(values) != len(set(values)):
        raise RuleError("QOTD_GUILD_IDS must not contain duplicate IDs.")
    return values


def token_from_environment(env: Mapping[str, str]) -> str:
    """Preserve QOTD_TOKEN and also accept the Go bot's production/development names."""
    for name in ("QOTD_TOKEN", "QOTD_BOT_PRODUCTION_TOKEN", "QOTD_BOT_DEVELOPMENT_TOKEN"):
        token = env.get(name, "").strip()
        if token:
            return token
    return ""


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the standalone Question of the Day bot.")
    parser.add_argument("--data-dir", type=Path, default=Path("qotd-data"))
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--sync-commands",
        action="store_true",
        help="Require successful command registration in all configured servers before starting",
    )
    action.add_argument(
        "--upgrade-database",
        action="store_true",
        help="Upgrade a stopped bot's local database and exit",
    )
    parser.add_argument(
        "--message-content", action="store_true", help="Enable history collection and full archives"
    )
    args = parser.parse_args()
    os.umask(0o077)
    database = args.data_dir / "qotd.sqlite3"
    if args.upgrade_database:
        if not database.is_file():
            parser.error("No QOTD database was found in --data-dir.")
        try:
            store = Store(database, upgrade=True)
        except (RuntimeError, sqlite3.Error) as exc:
            parser.error(f"Could not upgrade the QOTD database: {exc}")
        store.close()
        print("QOTD database is ready for the start timer.")
        return
    token = token_from_environment(os.environ)
    if not token:
        parser.error(
            "Set QOTD_TOKEN, QOTD_BOT_PRODUCTION_TOKEN, or QOTD_BOT_DEVELOPMENT_TOKEN "
            "in the environment."
        )
    try:
        guilds = guild_list(os.environ.get("QOTD_GUILD_IDS", ""))
    except RuleError as exc:
        parser.error(f"QOTD_GUILD_IDS: {exc}")

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    args.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        store = Store(database)
    except RuntimeError as exc:
        parser.error(str(exc))
    try:
        bot = Bot(
            store,
            guilds,
            args.data_dir / "backups",
            sync=True,
            message_content=args.message_content,
            require_sync=args.sync_commands,
        )
        bot.run(token, log_handler=None)
    finally:
        store.close()


if __name__ == "__main__":
    main()
