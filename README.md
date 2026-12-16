# Question of the Day

QOTD posts a question in a Discord channel on a schedule and opens a thread
for replies. Each server has its own deck of questions and posting schedule.

## Run the bot in a test server

Use Python 3.12 and [uv](https://docs.astral.sh/uv/). QOTD has been tested on
64-bit Linux. Run this command from the project directory.

```sh
uv sync --locked --python 3.12
```

Create a **dedicated application** in the [Discord Developer Portal](https://discord.com/developers/applications)
and install its bot and application commands in your test server. Every launch
replaces the application's commands in each configured server.

Give the bot **View Channel**, **Send Messages**, **Embed Links**, **Read Message History**
and **Create Public Threads** in the posting channel. It also needs **Manage Threads**
to reopen locked threads and **Attach Files** where you download history.

Replace `YOUR_SERVER_ID` with the test server ID. In Bash, enter the token at
the hidden prompt to keep it out of your shell history.

```bash
read -rsp 'Discord bot token: ' QOTD_TOKEN
printf '\n'
export QOTD_TOKEN
export QOTD_GUILD_IDS='YOUR_SERVER_ID'

uv run --locked qotd --data-dir ./qotd-data --sync-commands
```

Leave the bot running. In Discord, run `/qotd config get` as the server owner
or an administrator to check that the commands are available.

## Schedule your first question

1. Choose the posting channel with `/qotd config channel`.
2. Add a prompt with `/qotd questions add`. Repeat for each question.
3. Run `/qotd config start`. By default, the first question goes out in 24 hours
   and the bot posts daily. Set `at_utc` to a time in `YYYY-MM-DD HH:MM` UTC
   to choose a different first post time.
4. Check the next posting time with `/qotd config get` and the next question
   with `/qotd questions queue`.

Keep the machine awake and the `qotd-data/` directory private. It can contain
questions and discussion replies.

## Guides

- [Change the interval, test a restart or run QOTD at boot](docs/running.md)
- [Manage decks and import questions from JSON or Discord](docs/decks.md)
- [Recover a delivery, back up data or upgrade the database](docs/recovery.md)
- [Export replies and reactions from the original QOTD channel](docs/export.md)

## Working on the bot

The bot uses [discord.py 2.7.1](https://pypi.org/project/discord.py/2.7.1/).
From the project directory you can run the offline test suite and check the
available launch options.

```sh
uv run --locked python -m unittest discover -s tests -v
uv run --locked qotd --help
```
