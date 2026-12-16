"""Token selection is compatible with both standalone and Go-suite environments."""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from qotd.__main__ import main, token_from_environment


class TokenEnvironmentTests(unittest.TestCase):
    def test_selection_and_fallbacks(self):
        cases = [
            ({}, ""),
            ({"QOTD_TOKEN": "  standalone  "}, "standalone"),
            ({"QOTD_BOT_PRODUCTION_TOKEN": " production "}, "production"),
            ({"QOTD_BOT_DEVELOPMENT_TOKEN": " development "}, "development"),
            ({"QOTD_BOT_PRODUCTION_TOKEN": "  ", "QOTD_BOT_DEVELOPMENT_TOKEN": "dev"}, "dev"),
            ({"QOTD_BOT_PRODUCTION_TOKEN": "prod", "QOTD_BOT_DEVELOPMENT_TOKEN": "dev"}, "prod"),
            ({"QOTD_TOKEN": "old", "QOTD_BOT_PRODUCTION_TOKEN": "prod"}, "old"),
        ]
        for environment, expected in cases:
            with self.subTest(keys=tuple(environment)):
                self.assertEqual(token_from_environment(environment), expected)

    def test_main_syncs_on_start_and_preserves_token_selection_and_manual_option(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp) / "data"
            argv = ["qotd", "--data-dir", str(data)]
            environment = {
                "QOTD_BOT_PRODUCTION_TOKEN": "production-fixture",
                "QOTD_BOT_DEVELOPMENT_TOKEN": "development-fixture",
                "QOTD_GUILD_IDS": "123456789, 987654321",
            }
            for extra in ([], ["--sync-commands"]):
                with (
                    self.subTest(extra=extra),
                    patch.object(sys, "argv", [*argv, *extra]),
                    patch.dict(os.environ, environment, clear=True),
                    patch("qotd.__main__.os.umask"),
                    patch("qotd.__main__.Store") as store,
                    patch("qotd.__main__.Bot") as bot,
                ):
                    main()
                    bot.assert_called_once_with(
                        store.return_value,
                        ("123456789", "987654321"),
                        data / "backups",
                        sync=True,
                        message_content=False,
                        require_sync=bool(extra),
                    )
                    bot.return_value.run.assert_called_once_with(
                        "production-fixture", log_handler=None
                    )
                    store.return_value.close.assert_called_once()

    def test_missing_token_exits_before_creating_data_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            data_dir = Path(temp) / "data"
            with (
                patch.object(sys, "argv", ["qotd", "--data-dir", str(data_dir)]),
                patch.dict(os.environ, {}, clear=True),
                patch("qotd.__main__.os.umask"),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as raised,
            ):
                main()
            self.assertEqual(raised.exception.code, 2)
            self.assertFalse(data_dir.exists())


if __name__ == "__main__":
    unittest.main()
