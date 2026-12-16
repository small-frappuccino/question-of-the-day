# question of the day!

QOTD posts a question from your deck on a schedule and opens a Discord thread for
the answers. You can run it on your own machine and set up a separate deck and
schedule for each server.

## Run QOTD on your machine

The bot uses Python 3.12 and has been tested on 64-bit Linux. With [uv](https://docs.astral.sh/uv/)
installed, open a terminal in this project directory and install the dependencies.

```sh
uv sync --locked --python 3.12
```

Create a dedicated application in the Discord Developer Portal and install its
bot and application commands in a test server. In the channel you want to post
to, give the bot **View Channel**, **Send Messages**, **Embed Links**, **Read
Message History**, and **Create Public Threads**. Give it **Manage Threads** if
it needs to reopen locked threads, and **Attach Files** wherever you plan to
download history through a slash command.

In Bash, use the commands below to enter the bot token without displaying it
or putting it in your shell history. Replace `YOUR_SERVER_ID` with the ID of
your test server. Use a comma-separated list if you're setting up more than one
server.

```bash
read -rsp 'Discord bot token: ' QOTD_TOKEN
printf '\n'
export QOTD_TOKEN
export QOTD_GUILD_IDS='YOUR_SERVER_ID'

uv run --locked qotd --data-dir ./qotd-data --sync-commands
```

Look for the command registration result in the terminal, then try
`/qotd config get` in your server. QOTD replaces this application's guild command
list in each configured server on every launch. With `--sync-commands`, any
registration failure stops startup. On a regular launch the bot logs rejected
registrations and continues. A registration that takes longer than 45 seconds
stops startup in either mode.

If you're coming from the Go bot, QOTD also accepts its token variables. It
uses the first nonempty value from `QOTD_TOKEN`, `QOTD_BOT_PRODUCTION_TOKEN`,
and `QOTD_BOT_DEVELOPMENT_TOKEN`, in that order.

If you want to bring in older questions or save the text of discussion replies,
enable [Message Content](https://docs.discord.com/developers/events/gateway#message-content-intent)
in the Discord Developer Portal and add `--message-content` to the launch command.
History collection requires both settings. Without them, discussion snapshots may
have only message metadata.

## Schedule your first question

1. Choose a channel with `/qotd config channel`.
2. Add a few prompts with `/qotd questions add` or
   [import them from JSON](#add-questions-from-a-json-file). Check their order
   with `/qotd questions list`.
3. Set the interval with `/qotd config cadence seconds:86400` for daily posts.
   A day is the default. You can use any whole-second interval from 1 to 31,536,000.
4. Use `/qotd config start` to start the timer. Leave `at_utc` blank to wait one
   interval, or give it a UTC time in `YYYY-MM-DD HH:MM` or `YYYY-MM-DD HH:MM:SS`
   format. The time can be anywhere from the current UTC second through the next
   365 days.

Use `/qotd config get` to see when the next slot starts and
`/qotd questions queue` to see the current slot and the next ready question.
Use `/qotd config stop` before switching decks or changing the interval, then
start the timer again. Stopping prevents new deliveries from being reserved.
QOTD can still finish a delivery that was already reserved. Check
`/qotd pending` if you're waiting for one. Manual posting is currently disabled.

If you want someone else to manage the deck, a server owner or administrator can
give their role access through `/qotd config role`. The question numbers shown in
Discord follow the deck order, so check the list again after moving or removing
questions. Resetting a deck makes used questions ready again in the same order
and clears its local post and snapshot records. Its Discord messages and threads
stay where they are.

## Keep the bot running

Before adding QOTD to your regular server, try two consecutive 40-second slots
in the test server with at least two ready questions. Check that the slash
commands and permissions work, nothing appears before the timer, and each slot
gets one question and thread across a restart. When you're ready, install the
application in your regular server, update `QOTD_GUILD_IDS`, and restart QOTD.
Choose a channel and start the schedule there.

Leave the machine awake when you want questions to go out. If you want QOTD to
start at boot, run the launch command through your usual service manager.
Set the working directory to this project, give the service the token and
server IDs through its environment, and use an absolute `--data-dir` path so
it opens the same database every time.

Run one QOTD process for each bot and its database. By default the database is
`qotd-data/qotd.sqlite3` and history import backups go in `qotd-data/backups/`.
Keep the data directory and backups private. They can contain question text and
Discord discussion, and QOTD keeps that data until you remove it. Back up the
whole directory with the bot stopped, or use SQLite's backup API for a live
database. If you're also running the Go suite, include this Python bot's data
directory in your own backup routine.

### What happens after a restart

The first scheduled time stays the anchor for future posts. When the bot comes
back after downtime, it checks the current slot. Earlier slots that were never
claimed are skipped. For a daily 18:30 UTC schedule, a restart at 19:30 UTC can
still deliver that day's question if the slot is open and a question is ready.
The next slot is still at 18:30 UTC the following day.

A slow Discord response or rate limit can delay a post beyond its slot's start.
The bot finishes any pending delivery in the channel before claiming another
one there. If the result of sending the question is unclear, follow
[the recovery steps below](#recover-a-failed-delivery).

QOTD marks the question as previous after 24 hours and starts archiving after
48 hours, measured from the scheduled time. It copies up to 100 thread messages
per pass into SQLite. The Discord thread can stay open for replies.

### Check when a question went out

The database stores the first due time in `guilds.first_due_at`.
`publication_log` records the scheduled time, reservation time, and verified
Discord posting time in UTC Unix seconds, along with the interval used for that
post. A blank publication time means there's no verified posting time on
record. Enter your server ID as the `?` parameter to see the latest 20 records.

```sql
SELECT p.id, datetime(l.scheduled_at_s, 'unixepoch') AS due_utc,
       datetime(l.published_at_s, 'unixepoch') AS published_utc, l.cadence_seconds,
       l.published_at_s - l.scheduled_at_s AS late_seconds
FROM publication_log AS l JOIN posts AS p ON p.id = l.post_id
WHERE p.guild = ? ORDER BY p.id DESC LIMIT 20;
```

## Recover a failed delivery

Run `/qotd pending` to find the delivery ID and see where the bot got to.

- **Queued** means the question is reserved and the bot can try sending it.
  Check the delivery channel and the bot's permissions if it stays here.
- **Thread** means the question is already on Discord. The bot has saved the
  message ID and will find or create the discussion thread from that message.
  See [Discord's documentation on threads](https://docs.discord.com/developers/topics/threads#public--private-threads).
- **Sending** means the bot needs someone to check whether the question reached
  Discord. If you find the message, a server owner or administrator can run
  `/qotd resolve` with the delivery ID and the verified `message_id`. If you've
  checked the channel and the message is absent, use `/qotd resolve` with
  `retry:true` to let the bot try again.

If you need to give up on a pending delivery, first check that neither the
question message nor its thread is on Discord. A server owner or administrator
can then run `/qotd discard confirmed_absent:true` with the delivery ID. This
returns the question to the deck and pauses automatic delivery for that slot if
it's still current.

## Bring in questions you already have

### Add questions from a JSON file

Create a deck with `/qotd config deck deck:revised name:Revised Questions`.
Run `/qotd questions import_json deck:revised` and attach your `.json` file in
the `file` option. Use a UTF-8 JSON array with 1–500 question strings and keep
the file at or below 1 MiB.

```json
[
  "Which fictional world would you visit for a day?",
  "What would you bring back as a souvenir?"
]
```

QOTD checks the whole file before adding any questions. It appends them as ready
in file order, and your active deck and timer stay as they were. If Discord
doesn't show a confirmation, check the deck before running the command again.
Each successful run appends another copy.

### Bring in questions from Discord history

Use `/qotd history collect` to save matching questions from a channel without
changing your deck. Use `/qotd questions import` to bring them into a deck as
used questions. Supply the source bot or user IDs when importing. You'll also
need permission to view and read the source channel.

Before it replaces any matching draft, ready, or disabled entries, the bot writes
a text file with one collected question per line under `backups/` in your bot's
data directory. Keep a separate database backup if you might want to restore the
deck, including its old order, statuses, or authors. The import skips questions
that already match a used or reserved entry and puts the imported questions in
date order before the first remaining draft, ready, or disabled question.

Both commands scan up to 5,000 messages at a time. If you hit that limit, run
the command again with a later UTC start date. A server owner or administrator
can download the collected questions with `/qotd history export`, or use
`/qotd history dedup` to remove matching draft, ready, or disabled questions
from a deck.

## Upgrade an existing database

Stop QOTD, back up its data directory, and run the upgrade from the project
directory. Use the same `--data-dir` path you normally launch the bot with.
The upgrade works locally without a Discord connection.

```sh
uv run --locked qotd --upgrade-database --data-dir ./qotd-data
```

Your questions, publication records, and discussion deadlines carry over.
Schema 4 fills in the old scheduled and published times where an exact slot
timestamp or Discord message ID is available. The old reservation times and
per-post intervals stay blank. A schema 2 database keeps its first slot and
running or stopped state, with the saved interval converted from minutes to
seconds. A schema 1 database starts stopped with a one-day interval.

Keep the copy you made before upgrading if you might need to go back to an older
release.

## Export replies and reactions from the original QOTD channel

This separate export is set up for the original QOTD channel and its three
historical bots. It starts with the saved message from May 26, 2025 and reads
the channel and its accessible active and archived public threads. Use the same
token environment variables as the bot. The Discord application needs Message
Content enabled, and the bot needs View Channel and Read Message History in
the original channel.

```sh
uv run --locked python -m scripts.export_question_feedback
```

The old `scripts/export_bot_questions.py` command runs the same export.
By default the files go in `qotd-data/history-export`. Use `--output-dir` if you
keep your data elsewhere.

- `history.sqlite3` keeps the question inventory, user messages, reactions,
  and links between messages and questions.
- `questions.csv` has one row per post, even when a question was asked twice.
  It includes `created_at_utc`, the question, the full embed description and
  footer, the bot ID, the post link, and engagement counts. Blank reaction
  counts mean reaction data is unavailable for the post.
- `feedback.csv` has one row per user message, including its text and a link
  back to Discord. Match its `question_id` with the `message_id` in
  `questions.csv`. The `link_method` shows how the exporter found the question.
  A question's own thread (`thread`) takes priority. In the main channel, a
  direct reply (`reply`) takes priority over the last question posted before
  the message (`channel_window`). Other threads can also link through a reply
  chain (`reply_chain`). A blank link means the exporter found no match.

Open Discord IDs as text in your spreadsheet so it keeps all the digits. The
reaction totals can include bot reactions. If you're comparing responses to
different prompts, read the replies alongside the counts. Keep the export
somewhere private since it includes user messages and author IDs.

Each run scans again so it can pick up new replies to old questions and refresh
reaction counts. Discord IDs keep rows from duplicating, and the export retains
previously collected records if they disappear from the accessible history.
Use `--batch` to change the 50 messages per request (1–100), `--interval` to
change the one-second spacing between history requests, and `--timeout` to
change the one-hour collection deadline.

If the scan fails, the previous records and CSVs stay in place. If the scan
finishes and CSV writing fails after SQLite is updated, run the same command
with `--export-only` to rebuild both CSVs without contacting Discord.

## Working on the bot

The bot uses [discord.py 2.7.1](https://pypi.org/project/discord.py/2.7.1/).
From the project directory you can run the offline test suite and check the
available launch options.

```sh
uv run --locked python -m unittest discover -s tests -v
uv run --locked qotd --help
```

See the [behavioral contract](CONTRACT.md) for details about scheduling and
recovery, the [validation record](VALIDATION.md) for the checks recorded for
this release, and the [legacy analysis](LEGACY-ANALYSIS.md) for how this version
relates to the Go bot.
