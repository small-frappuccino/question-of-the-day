# Delivery recovery and database maintenance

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

## Back up the database

Run one QOTD process for each bot and its database. By default the database is
`qotd-data/qotd.sqlite3` and history import backups go in `qotd-data/backups/`.
Keep the data directory and backups private. They can contain question text and
Discord discussion, and QOTD keeps that data until you remove it. Back up the
whole directory with the bot stopped, or use SQLite's backup API for a live
database. If you're also running the Go suite, include this Python bot's data
directory in your own backup routine.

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
