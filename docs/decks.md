# Manage question decks

Each server starts with a default deck. Use `/qotd questions add` to append a
ready question and `/qotd questions list` to check the order.

If you want someone else to manage the deck, a server owner or administrator can
give their role access through `/qotd config role`. The question numbers shown in
Discord follow the deck order, so check the list again after moving or removing
questions. Resetting a deck makes used questions ready again in the same order
and clears its local post and snapshot records. Its Discord messages and threads
stay where they are.

## Add questions from a JSON file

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

To schedule the new deck, stop the timer with `/qotd config stop` if it is running.
Select the deck with `/qotd config activate deck:revised`, set its channel with
`/qotd config channel`, then [start the timer](running.md#schedule-posts).

## Bring in questions from Discord history

If you want to bring in older questions or save the text of discussion replies,
enable [Message Content](https://docs.discord.com/developers/events/gateway#message-content-intent)
in the Discord Developer Portal and add `--message-content` to the launch command.
History collection requires both settings. Without them, discussion snapshots may
have only message metadata.

Use `/qotd history collect` to save matching questions from a channel without
changing your deck. Use `/qotd questions import` to bring them into a deck as
used questions. Supply the source bot or user IDs when importing. You'll also
need permission to view and read the source channel.

Before it replaces any matching draft, ready, or disabled entries, the bot writes
a text file with one collected question per line under `backups/` in your bot's
data directory. Keep a separate [database backup](recovery.md#back-up-the-database)
to restore the old deck order, statuses or authors. The import skips questions
that already match a used or reserved entry and puts the imported questions in
date order before the first remaining draft, ready, or disabled question.

Both commands scan up to 5,000 messages at a time. If you hit that limit, run
the command again with a later UTC start date. A server owner or administrator
can download the collected questions with `/qotd history export`, or use
`/qotd history dedup` to remove matching draft, ready, or disabled questions
from a deck.
