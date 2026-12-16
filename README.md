# Hermes Proactive Assistant

A standalone [Hermes Agent](https://hermes-agent.nousresearch.com/docs/) plugin for Discord. It looks for an idea worth acting on, even if there is no deadline or status change. It can propose a next step, but it cannot carry it out on your behalf.

For example, if one conversation mentions hand-entering inventory and another mentions a barcode scanner that exports CSV, Proactive Assistant might suggest a small test import before the next stocktake. If it finds no useful connection, it stays quiet.

## How it works

- Six local review slots: 08:00, 10:00, 13:00, 16:00, 19:00 and 21:00. No catch-up. At most three notifications per local day, spaced at least 90 minutes apart. No message quota to fill.
- Each slot can start at most one single-turn Hermes judgment. No model call for empty context or unchanged ordinary reviews. Each CLI invocation has a 75-second client timeout. These are activity limits, not a subscription spending cap.
- A configured 13:00 research slot checks selected public RSS/Atom feeds even if conversations are unchanged. It uses matching headlines, not full articles. The model must relate a headline to personal context and choose a source; code attaches its actual URL. No matches means silence. Without feed settings this is an ordinary slot.
- The model receives up to 24 context excerpts and 16 recent suggestions with feedback. It returns one structured candidate or abstains. Code checks the evidence references, filters duplicates, applies the schedule and sends through `hermes send`. Evidence references establish provenance, not factual accuracy.
- Assistant replies tell the model what has already been discussed. They cannot support a suggestion. A connection needs citations from distinct sources or a matched research headline. A new approach can come from one thread, but it must name a method whose terms do not all appear together in any one excerpt. Code rejects an action phrase already present in the excerpts, ignoring case and punctuation. Detecting paraphrases and judging usefulness still depend on the model.
- The ledger reserves the send before calling Discord. Only a positive receipt with a message ID counts as delivered. Ambiguous sends block further attempts pending owner reconciliation, rather than risking repeated messages.

## Setup

Requires Python 3.11+, Hermes with Discord, `hermes send --json` and safe-mode `hermes chat` supporting `--format stream-json`, the built-in `context_engine` toolset and an authenticated `openai-codex` provider. The plugin uses Python's standard library. Use one private Hermes profile per owner.

```sh
hermes plugins install LuisMunozVillarreal/hermes-plugin-proactive-assistant --enable
H=${HERMES_HOME:-$HOME/.hermes}
P=$H/plugins/hermes-plugin-proactive-assistant
D=$H/plugin-data/hermes-plugin-proactive-assistant
mkdir -p "$H/scripts" "$D"
chmod 700 "$D"
cp "$P/initiative_cron.py" "$H/scripts/initiative_cron.py"
```

Create `$D/config.json` with mode `0600`. Replace the example IDs with your Discord user ID, source channel or thread IDs as stored by Hermes, and a private destination channel ID. Keep the destination separate from source conversations. Set `enabled` to `true` when ready. Installation alone does not start reviews.

```json
{
  "enabled": false,
  "owner_id": "123",
  "chat_ids": ["456", "789"],
  "target": "discord:987",
  "timezone": "Europe/London",
  "model": "gpt-6-luna",
  "memory": false,
  "dashboard_paths": [],
  "github": false,
  "gmail": false,
  "calendar": false,
  "research_feeds": ["https://www.djangoproject.com/rss/weblog/"],
  "research_topics": ["Django"]
}
```

Register **one** script-only job, using the same timezone as the config. The script owns notification delivery, so cron output stays local. Do not attach a second agent, digest or monitor.

```sh
hermes cron create '0 8,10,13,16,19,21 * * *' \
  --name 'Hermes Proactive Assistant' --script initiative_cron.py --no-agent \
  --timezone Europe/London --catch-up off --deliver local
python "$P/run.py" control status
```

A manual `python "$P/run.py" tick` is a real review, not a preview. It only runs during an eligible hour, and shares that hour's slot with cron. Use `hermes cron list` to inspect failures. Pause any prior suggestion job separately if replacing it.

## Privacy and sources

Only select conversations and accounts whose data you are allowed to process. Excerpts and recent feedback go to the configured model provider and may be stored in Hermes session history. Suggestions may reveal details from any enabled source to anyone who can read the destination. Use private channels. Configuration and the SQLite ledger live under `$D`, not in the repository. The ledger retains suggestions, evidence IDs, receipts and feedback until removed locally.

- Chat: up to 20 recent user and assistant messages across explicitly listed Discord chats from the last 24 hours, filtered by session owner. Shared sessions can include other participants. Use at most 64 chat IDs. Alternatively, replace `chat_ids` with `"discord_guild_id": "1234"` to include current and future threads in one private server, excluding the destination channel. Do not set both.
- `memory`: first 800 characters of `memories/MEMORY.md`. `dashboard_paths`: up to four trusted local text snapshots, absolute or relative to the profile. No live dashboard login.
- `github`: assigned open issues and pull requests requesting your review via the active `gh` account. `gmail` and `calendar`: recent unread inbox snippets and the next day's primary calendar summaries via the active `gws` account. These are optional read-only operations. Check which account each CLI uses before enabling. Unavailable optional sources are skipped.
- Research: one to three public HTTPS feeds, up to twelve title keywords, ten matching headlines, same-host links only. Requests use fixed URLs, never chat-derived search queries. Do not put credentials in URLs. Omit both settings to disable.

## Feedback

Use `/proactive status`, `/proactive pause` or `/proactive resume` in Discord as the configured owner. The local equivalent is `python run.py control status` from the plugin directory.

- `/proactive use 3` marks idea 3 as helpful. It does not execute it.
- `/proactive later 3` requests a repeat in the next available slot after 24 hours.
- `/proactive dismiss 3` suppresses that exact topic or text indefinitely. Ordinary duplicates are suppressed for seven days.
- `/proactive ignore 3` records a weak negative signal. No reply leaves feedback unknown. Recent feedback informs future judgments without retraining a model.
- `/proactive resolve 3` clears an unconfirmed delivery **after you check the channel**. It does not resend the message or fabricate a receipt.

## Development

```sh
python -m unittest discover -s tests
hermes plugins doctor --ci .
hermes plugins validate .
```

Tests use temporary profiles and simulated transports. They do not send Discord messages or access personal accounts.
