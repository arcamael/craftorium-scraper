# craftorium

Per-user Telegram data warehouse. Ingests every message from registered groups into
MongoDB, derives per-user data (the Dreamer's Questionnaire in both formats, AI-clustered
topics), and projects an explicit **dream-goals → topics → messages** graph for tracking
whether members act toward their stated dreams.

Everything keys on the Telegram user id, so the same person intersects across future groups,
and stored messages are the durable record (they survive deletion in Telegram).

## Setup

Python 3.12, MongoDB Atlas. Configure `.env`:

```
TELEGRAM_API_ID=...            # https://my.telegram.org
TELEGRAM_API_HASH=...
TELEGRAM_CHANNEL=wellcomeCraft # default group username
MONGODB_URI=mongodb+srv://...  # Atlas connection string
MONGODB_DB=craftorium
# ANTHROPIC_API_KEY=...        # optional — see "AI: offline vs API" below
```

```
pip install -r requirements.txt
python -m craftorium init-db
python -m craftorium add-group --name wellcomeCraft
```

## Pipeline

Four incremental, idempotent stages:

| Stage | Command | Does |
|-------|---------|------|
| ingest | `ingest --group X [--full] [--limit N]` | pull all messages → `messages` + `users` |
| questionnaire | `questionnaire --group X` | extract both questionnaire formats → `users.questionnaire*` + `dream_goals` |
| topics | `topics --group X [--user @u] [--refresh]` | AI-cluster messages into topics with dream-goal links |
| graph | `graph --group X` (or `--user @u [--export\|--html]`) | rebuild `edges`; `--export` prints node-link JSON; `--html` renders a labeled per-user graph page |

Other commands: `daily` (runs all four incrementally), `profile --user @u`, `stats`,
`dashboard [--out dashboard.html]`, `ai-status`, `import-results`.

## AI: offline (local Claude Code) vs API

The two AI stages (questionnaire extraction, topic clustering) run through a provider,
chosen automatically:

- **`offline`** (default when `ANTHROPIC_API_KEY` is **unset**) — no API calls. AI requests
  are written to `ai_pending.jsonl` and served from on-disk caches. Use this for the
  **bulk / initial** analysis of a new group: let local Claude Code do it, no per-token cost.
- **`api`** (default when `ANTHROPIC_API_KEY` **is set**) — calls the Anthropic API. Use this
  for the unattended **daily cron**, where the incremental volume is small.

Force a provider with `AI_PROVIDER=offline|api`.

### Offline workflow (bulk analysis via Claude Code)

```
python -m craftorium questionnaire --group X   # cache-misses → queued, not analyzed
python -m craftorium topics --group X           # (offline = full re-cluster per user)
python -m craftorium ai-status                   # shows pending requests + next step
#   → have Claude Code read ai_pending.jsonl, analyze each request against the same
#     prompts/schemas, and write ai_results.jsonl ({"kind","key","result"} per line)
python -m craftorium import-results              # fold results into the caches
python -m craftorium questionnaire --group X     # re-run: cache hits → written to Mongo, no API
python -m craftorium topics --group X
python -m craftorium graph --group X
```

The on-disk caches (`ai_verdict_cache.json`, `topics_cache.json`) are the bridge: once a
result is cached, both providers return it without any API call. So work done offline is
never re-billed if you later switch to `api`.

### Daily cron (API)

Set `ANTHROPIC_API_KEY`, then schedule:

```
0 6 * * *  cd /path/to/craftorium-scraper && .venv/bin/python -m craftorium daily
```

## Notes

- Secrets and personal-data outputs are gitignored: `.env`, `*.session`, the caches,
  `ai_pending.jsonl` / `ai_results.jsonl`, and `dashboard.html`.
- `counter.py` is a standalone message-count utility, superseded by `stats` / `dashboard`.
