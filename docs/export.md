# Export replies and reactions from the original QOTD channel

This separate export is set up for the original QOTD channel and its three
historical bots. It starts with the saved message from May 26, 2025 and reads
the channel and its accessible active and archived public threads. Use the same
token environment variables as the [bot](running.md#register-commands). The Discord application needs Message
Content enabled, and the bot needs View Channel and Read Message History in
the original channel.

```sh
uv run --locked python tools/export_question_feedback.py
```

The compatibility script [tools/export_bot_questions.py](../tools/export_bot_questions.py) runs the same export.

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
