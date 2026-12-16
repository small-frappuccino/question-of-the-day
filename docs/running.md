# Run QOTD

Follow the [first launch instructions](../README.md) to connect the bot to a test server.

## Register commands

For multiple servers, set `QOTD_GUILD_IDS` to a comma-separated list of distinct
server IDs. On each launch, QOTD replaces the application's command list in each
configured server. Check the terminal for the registration result.

With `--sync-commands`, any registration failure stops startup. On a regular
launch the bot logs rejected registrations and continues. A registration that takes longer than 45 seconds
stops startup in either mode.

If you're coming from the Go bot, QOTD also accepts its token variables. It
uses the first nonempty value from `QOTD_TOKEN`, `QOTD_BOT_PRODUCTION_TOKEN`,
and `QOTD_BOT_DEVELOPMENT_TOKEN`, in that order.

## Schedule posts

1. Choose a channel with `/qotd config channel`.
2. Add a few prompts with `/qotd questions add` or
   [import them from JSON](decks.md#add-questions-from-a-json-file). Check their order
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
[`/qotd pending`](recovery.md#recover-a-failed-delivery) if you're waiting for one.
Manual posting is currently disabled.

## Keep the bot running

Before adding QOTD to your regular server, try two consecutive 40-second slots
in the test server with at least two ready questions. Set the interval with
`/qotd config cadence seconds:40` before starting the timer.
Check that commands work and no question appears early. Restart the bot
between posts and verify that each slot gets one question and one thread.

When you're ready, install the
application in your regular server, update `QOTD_GUILD_IDS`, and restart QOTD.
Choose a channel and start the schedule there.

Leave the machine awake when you want questions to go out. If you want QOTD to
start at boot, run the launch command through your usual service manager.
Set the working directory to this project, give the service the token and
server IDs through its environment, and use an absolute `--data-dir` path so
it opens the same database every time.

Run one QOTD process per bot and database. Keep the data directory private and
[back it up](recovery.md#back-up-the-database) before an upgrade.

## What happens after a restart

The first scheduled time stays the anchor for future posts. When the bot comes
back after downtime, it checks the current slot. Earlier slots that were never
claimed are skipped. For a daily 18:30 UTC schedule, a restart at 19:30 UTC can
still deliver that day's question if the slot is open and a question is ready.
The next slot is still at 18:30 UTC the following day.

A slow Discord response or rate limit can delay a post beyond its slot's start.
The bot finishes any pending delivery in the channel before claiming another
one there. If the result of sending the question is unclear, follow
[the recovery steps](recovery.md#recover-a-failed-delivery).

QOTD marks the question as previous after 24 hours and starts archiving after
48 hours, measured from the scheduled time. It copies up to 100 thread messages
per pass into SQLite. To save reply text, [enable Message Content](decks.md#bring-in-questions-from-discord-history). The Discord thread can stay open for replies.

## Check when a question went out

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
