# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project is

A personal, single-user Telegram bot that manages a todo list. Free-text messages are parsed by Claude (Haiku) into structured tasks stored in MariaDB. Cron scripts send summaries and reminders. Tasks optionally sync both ways with a Notion database.

## Running and testing

```bash
source venv/bin/activate
set -a; source .env; set +a

python bot.py              # run the bot (Ctrl+C to stop); also creates/migrates the DB tables
python scheduler.py        # send the daily summary now
python google_calendar.py  # one-time calendar login, needs a browser
```

There are no automated tests. Verify changes by running the bot and sending it messages.

## Environment

Copy `.env.example` to `.env`. Required: `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID`, `ANTHROPIC_API_KEY`, `DB_PASSWORD`. Optional: `NOTION_API_KEY` + `NOTION_DATABASE_ID` (Notion sync), `CALENDAR_NAMES` (calendars besides the primary one).

Google Calendar needs `credentials.json` and `token.json` in the project root (see README).

**The GitHub repo is public.** Tokens, private URLs and calendar links belong in `.env`, never in code.

## Architecture

All modules import `config`, which reads the env vars at import time.

| File | Role |
|------|------|
| `bot.py` | Telegram handlers, Notion push worker, entry point |
| `config.py` | Env vars and the `CATEGORIES` list |
| `db.py` | All MariaDB access via PyMySQL, one connection per call; `init_db()` holds the schema and migrations |
| `claude_client.py` | `parse_task()`: calls the Anthropic API via `httpx` with a JSON schema; falls back to the raw text on any error |
| `notion.py` | Notion REST API: `push_pending()` (DB → Notion), `sync_from_notion()` (Notion → DB) |
| `google_calendar.py` | Reads today's and tomorrow's events |
| `telegram_send.py` | `send()` for the cron scripts: retries, message splitting, token-free errors |
| `formatting.py`, `parsing.py` | Pure output and input helpers (dates, categories, recurrence, message splitting) |
| `url_capture.py` | Fetches the page title for messages that are just a link |
| `interesting_reads.py` | Looks for new AI newsletter issues for the daily summary |

Started by cron on the server (CentOS 7), independently of the bot process:

| Script | Schedule | Purpose |
|--------|----------|---------|
| `keepalive.sh` | every 5 min | Starts `bot.py` if it isn't running |
| `reminder_check.py` | every minute | Sends due reminders |
| `scheduler.py` | 08:00 | Notion → DB sync, then the daily summary |
| `evening.py` | 20:00 | Evening check-in |
| `weekly_review.py` | Sunday 18:00 | Weekly review of stale tasks |

Logs are in `logs/`. After deploying, restart `bot.py` first: only the bot runs `init_db()`.

### Rules that are easy to break

- **Don't block the event loop.** Call anything that uses the network (Claude, Notion, calendar, links) through `asyncio.to_thread()`. Direct `db` calls are fine.
- **Never log Telegram URLs.** They contain the bot token. `bot.py` therefore silences `httpx` INFO logs, and `telegram_send.py` never lets an `httpx` exception escape.
- **Button data is limited to 64 bytes.** Undo buttons go through `_undo_button()`, which keeps longer payloads in memory.
- **In-memory state is lost on restart:** `EDIT_WAITING` (pending `/edit`), `UNDO_BATCHES`, and `ctx.user_data` (last shown task list, snapshots for undoing `/drop`).

### Notion sync

- **DB → Notion:** functions in `db.py` that change a mirrored field increment `tasks.notion_pending`; deleting a task adds its page to `notion_archive_queue`. The worker in `bot.py` pushes the queue after every update and every 5 minutes, so failed pushes are retried. Handlers never call Notion for this. Only the bot process may push, otherwise pages could be created twice.
- **Notion → DB:** `sync_from_notion()` runs daily and on `/sync`. Notion wins if a page was edited after `notion_synced_at`, except for tasks with a queued push. Writes made here pass `from_notion=True` so they aren't pushed back.
- Pages without a `Task ID` are imported as new tasks.

### Changing categories

Update `config.CATEGORIES`, the prompt in `claude_client.py`, `CATEGORY_EMOJI` in `formatting.py`, and the `category` ENUM in the database (`db.py` plus a migration).
