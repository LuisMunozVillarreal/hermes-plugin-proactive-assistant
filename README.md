# Hermes Proactive Assistant

A standalone [Hermes Agent](https://hermes-agent.nousresearch.com/docs/) plugin for Discord. It looks for an idea worth acting on, even if there is no deadline or status change. It can propose a next step, but it cannot carry it out on your behalf.

For example, if one conversation mentions hand-entering inventory and another mentions a barcode scanner that exports CSV, Proactive Assistant might suggest a small test import before the next stocktake. If it finds no useful connection, it stays quiet.

## How it works

- With `project_context` enabled, reviews run at 08:00 and 19:00 local time, with research at 13:00. The 10:00, 16:00 and 21:00 slots collect evidence only. No catch-up. At most three notifications per local day, spaced at least 90 minutes apart. Optional `trial_until` is a Unix timestamp in seconds, after which the job does no work.
- Each judgment follows the active profile's default model and provider. No fallback, model retries or tools. The ledger reserves a maximum of three requests and 48,000 tokens per UTC day, charging actual usage when known. Each prompt is at most 15,000 UTF-8 bytes, plus a 512-token framing allowance and at most 1,024 output tokens. Empty context and unchanged ordinary reviews skip inference. This limits activity, not subscription spend.
- With `research_queries`, the research slot searches merged public GitHub pull requests for the first locally matched approved phrase. Only literal preapproved phrases leave the host. Without a match it stays quiet. This takes precedence over the following feed mode.
- A configured 13:00 research slot checks selected public RSS/Atom feeds even if conversations are unchanged. By default it uses matching headlines. With `research_projects` enabled, it also looks for public GitHub projects related to configured interests and uses short descriptions. It does not read full articles. The model must relate a headline to personal context and choose a source; code attaches its actual URL. No matches means silence. Without feed settings this is an ordinary slot.
- The model receives a bounded sample from up to 80 excerpts and 16 recent suggestions with feedback. It can offer to complete outstanding work even when the underlying problem has been discussed. Code maps short citations to source records and selects the first eligible offer. The decisions table stores reason codes. Evidence references establish provenance, not factual accuracy.
- Assistant replies tell the model what has already been discussed. They cannot support a suggestion. A connection needs citations from distinct sources or a matched research headline. A new approach can come from one thread, but it must name a method whose terms do not all appear together in any one excerpt. Code rejects an action phrase already present in the excerpts, ignoring case and punctuation. Detecting paraphrases and judging usefulness still depend on the model.
- Email previews often describe the recipient's experience before describing a vacancy. The plugin filters common recruiting phrases before review and checks email-backed proposals for job advice before delivery. These wording checks are heuristics, not fact verification. Other mail can still support a concrete shortcut, such as a new export that removes manual data entry.
- The ledger reserves the send before calling Discord. Only a positive receipt with a message ID counts as delivered. Ambiguous sends block further attempts pending owner reconciliation, rather than risking repeated messages.

## Setup

Requires Hermes' Python environment, Discord, `hermes send --json` and an authenticated explicit default supporting Codex Responses or compatible Chat Completions with output limits. Unsupported routes fail closed. Use one private Hermes profile per owner.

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
  "project_context": true,
  "research_queries": ["android sync", "sqlite database locked"],
  "memory": false,
  "mnemosyne": false,
  "google_workspace": false,
  "research_projects": false,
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

- Chat: a rolling sample across explicitly listed Discord chats from the last 14 days, filtered by session owner. Shared sessions can include other participants. Use at most 64 chat IDs. Alternatively, replace `chat_ids` with `"discord_guild_id": "1234"` to include current and future threads in one private server, excluding the destination channel. Do not set both.
- Project mode retains up to 600 chat excerpts for up to 45 days and tracks goals, constraints and status by thread. Inferences cannot support a suggestion on their own. Dated mail and calendar evidence is refreshed from snapshots and expires by event date. Expiry cleanup runs at the next collection. Redaction is heuristic.
- In project mode enable `google_workspace` alongside `gmail` or `calendar`. Bounded searches include up to 400 days of travel mail, order deadlines, recruitment messages, calendar entries, and excerpts from message bodies and supported attachments. PDF text requires `pdftotext`. Coverage and cancellation matching are not guaranteed. The shorter preview-only Google options below apply outside project mode.
- Project mode also supports opt-in `whatsapp_groups` and `whatsapp_dms` for event excerpts from existing archive lists, `bridge_calls` and `bridge_sms` for recent missed-call and unread-at-capture counts, `personal_dashboard` for current follow-up counts, and `github_issues` and `github_ci` for recent activity counts in up to three `github_repos` entries of the form `owner/repo`. Local archive formats are deployment-specific. Missing or stale sources may yield nothing.
- `memory`: first 800 characters each of `memories/MEMORY.md` and `memories/USER.md`. `mnemosyne` reads up to four recent, stated, global facts from the local working memory database, excluding expired or replaced entries.
- `dashboard_paths`: up to four trusted local snapshots, absolute or relative to the profile. Plain text is truncated. Career JSON requires an `updated_at` timestamp with timezone within 14 days. Only active applications and actionable recruiter follow-ups contribute selected fields. No dashboard login or refresh.
- `github`: assigned open issues and pull requests requesting your review via the active `gh` account. Set `github_owner` to a login to use recently updated open PRs in that owner’s repositories instead, without changing accounts. `gmail` and `calendar`: recent unread inbox snippets and the next day's primary calendar summaries via the active `gws` account. Alternatively, `google_workspace` uses the profile’s Google Workspace skill and its virtual environment for the enabled Google sources: up to three recent non-promotional, non-social inbox subjects and snippets and five primary calendar entries in the next week. No email bodies, attachments or event descriptions go to the model. These are optional read-only operations. Check which account each CLI uses before enabling. Unavailable optional sources are skipped.
- Research: one to three public HTTPS feeds, up to twelve title keywords, ten matching headlines, same-host links only. For project discovery, use only public topic labels that may be sent to GitHub. Private excerpts are matched locally and are never used as search strings. Do not put credentials in URLs. Omit both settings to disable.

## Feedback

Use `/ideas status`, `/ideas pause` or `/ideas resume` in Discord as the configured owner. The local equivalent is `python run.py control status` from the plugin directory.

- `/ideas use 3` marks idea 3 as helpful. It does not execute it.
- `/ideas later 3` requests a repeat in the next available slot after 24 hours.
- `/ideas dismiss 3` suppresses that exact topic or text indefinitely. Ordinary duplicates are suppressed for seven days.
- `/ideas ignore 3` records a weak negative signal. No reply leaves feedback unknown. Recent feedback informs future judgments without retraining a model.
- `/ideas resolve 3` clears an unconfirmed delivery **after you check the channel**. It does not resend the message or fabricate a receipt.

## Development

```sh
python -m unittest discover -s tests
hermes plugins doctor --ci .
hermes plugins validate .
```

Tests use temporary profiles and simulated transports. They do not send Discord messages or access personal accounts.
