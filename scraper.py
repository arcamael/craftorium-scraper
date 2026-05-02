"""
Telegram channel scraper for #знайомство posts (Анкета Мрійника format).
Modes:
  --mode bootstrap   full history export
  --mode incremental only messages newer than last run
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import anthropic
import gspread
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
from telethon import TelegramClient
from telethon.tl.types import Channel, User

# ---------- Configuration ----------

load_dotenv()

API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
CHANNEL = os.environ["TELEGRAM_CHANNEL"]
SESSION_NAME = os.environ.get("TG_SESSION_NAME", "craftorium_session")

GS_CRED_FILE = os.environ["GSHEETS_CREDENTIALS_FILE"]
GS_SHEET_ID = os.environ["GSHEETS_SPREADSHEET_ID"]
GS_MAIN = os.environ.get("GSHEETS_MAIN_SHEET", "responses")
GS_SKIPPED = os.environ.get("GSHEETS_SKIPPED_SHEET", "skipped")
GS_LOG = os.environ.get("GSHEETS_LOG_SHEET", "run_log")

STATE_FILE = Path(os.environ.get("STATE_FILE", "last_run.json"))

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
AI_MODEL = os.environ.get("AI_MODEL", "claude-haiku-4-5")
AI_CACHE_FILE = Path(os.environ.get("AI_CACHE_FILE", "ai_verdict_cache.json"))

HASHTAG = "#знайомство"

# Field keys for the 9 questions, in the order they appear in the post and in the sheet.
STEP_KEYS = [
    "q1_name", "q2_superhero", "q3_holiday", "q4_sabbatical",
    "q5_million", "q6_auction", "q7_share", "q8_dream", "q9_billion",
]

MAIN_HEADERS = [
    "telegram_id", "username", "display_name", "message_date", "message_link",
    *STEP_KEYS,
]

SKIPPED_HEADERS = [
    "telegram_id", "username", "message_date", "message_link", "reason", "preview",
]

LOG_HEADERS = [
    "run_started_at", "mode", "found_total", "parsed_full",
    "parsed_partial", "skipped", "appended_new",
]

# ---------- AI extraction ----------

_AI_SYSTEM_PROMPT = """You analyze Ukrainian-language Telegram posts for the "Анкета Мрійника" (Dreamer's Questionnaire) — a 9-question self-introduction format.

The 9 questions, in order:
1. q1_name      — "Як мені би хотілося, щоб мене називали інші люди?" (the name they want to be called)
2. q2_superhero — "На кого я схожий(схожа) із супергероїв?" (which superhero or character they resemble)
3. q3_holiday   — "Моє улюблене свято?" (their favorite holiday)
4. q4_sabbatical — "Як би в мене була оплачувальна відпустка від праці на 3-6 місяців, як би я розвивався(розвивалася)?" (how they'd develop during a paid 3-6 month sabbatical)
5. q5_million   — "Як би в мене було 1 000 000 доларів, що би я купив(купила) в першу чергу?" (what they'd buy first with $1,000,000)
6. q6_auction   — "Як би була можливість прийняти участь у аукціоні, що би я виставив(виставила) на продаж?" (what they'd auction off)
7. q7_share     — "Чим я можу поділитися із людьми і отримав(отримала) би задоволення?" (what they could share with people for personal satisfaction)
8. q8_dream     — "Мрія" (their dream or life aspiration — what they hope to achieve)
9. q9_billion   — "Як би в мене було 1 000 000 000 доларів і купа вільного часу, чим би я займався(займалася)?" (what they'd do with $1,000,000,000 and abundant free time)

You will receive a forwarded message. Decide:

`is_anketa_mriynyka` is TRUE if and only if the user's first three responses, in document order, ATTEMPT to address questions 1, 2, and 3. Responses need not be literal or correct — Q1 needs any name/nickname, Q2 needs any character/figure/emotion/trait, Q3 needs any holiday/celebration/special day.

If `is_anketa_mriynyka` is TRUE, also extract the user's response to each question into the corresponding field. Posts often echo the question text before the answer — extract only the user's response, not the echoed question. Trim hashtags and step labels (e.g. "Перша сходинка"). Use an empty string for any field where no response is present.

If `is_anketa_mriynyka` is FALSE, set every answer field to an empty string."""

_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "is_anketa_mriynyka": {"type": "boolean"},
        **{key: {"type": "string"} for key in STEP_KEYS},
    },
    "required": ["is_anketa_mriynyka", *STEP_KEYS],
    "additionalProperties": False,
}

_ai_client: anthropic.Anthropic | None = None
_ai_cache: dict[str, dict | None] | None = None


def _get_ai_client() -> anthropic.Anthropic:
    global _ai_client
    if _ai_client is None:
        if not ANTHROPIC_API_KEY:
            raise RuntimeError("ANTHROPIC_API_KEY is not set in environment")
        _ai_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    return _ai_client


def _load_ai_cache() -> dict[str, dict | None]:
    global _ai_cache
    if _ai_cache is None:
        if AI_CACHE_FILE.exists():
            _ai_cache = json.loads(AI_CACHE_FILE.read_text())
        else:
            _ai_cache = {}
    return _ai_cache


def _save_ai_cache() -> None:
    if _ai_cache is not None:
        AI_CACHE_FILE.write_text(json.dumps(_ai_cache, indent=2, ensure_ascii=False))


def _ai_analyze(text: str) -> dict | None:
    """Return dict of q1..q9_billion answers if `text` is Анкета Мрійника, else None.

    Raises ``anthropic.APIError``, ``json.JSONDecodeError`` (or ``ValueError``) on AI failure.
    Result cached on disk by sha256(text). One Claude call extracts and verifies in a single pass.
    """
    cache = _load_ai_cache()
    key = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if key in cache:
        cached = cache[key]
        if cached is None:
            return None
        if isinstance(cached, dict):
            # Backfill any keys missing from older cache schemas (e.g. q8_dream).
            return {k: cached.get(k, "") for k in STEP_KEYS}
        # Legacy non-dict entry: fall through and re-analyze.

    response = _get_ai_client().messages.create(
        model=AI_MODEL,
        max_tokens=4096,
        system=[{
            "type": "text",
            "text": _AI_SYSTEM_PROMPT,
            "cache_control": {"type": "ephemeral"},
        }],
        messages=[{"role": "user", "content": text}],
        output_config={
            "format": {"type": "json_schema", "schema": _OUTPUT_SCHEMA}
        },
    )
    text_block = next((b.text for b in response.content if b.type == "text"), "")
    parsed = json.loads(text_block)

    if not parsed.get("is_anketa_mriynyka"):
        cache[key] = None
        _save_ai_cache()
        return None

    answers = {k: parsed.get(k, "") for k in STEP_KEYS}
    cache[key] = answers
    _save_ai_cache()
    return answers


def is_anketa_mriynyka(text: str) -> bool:
    """True iff message has #знайомство and AI confirms first 3 answers match questions 1-3."""
    if not text or HASHTAG not in text:
        return False
    return _ai_analyze(text) is not None


def parse_message(text: str) -> dict | None:
    """Return dict with q1..q9_billion fields, or None if not Анкета Мрійника."""
    if not text or HASHTAG not in text:
        return None
    return _ai_analyze(text)


def count_filled(parsed: dict) -> int:
    return sum(1 for v in parsed.values() if v)


# ---------- Google Sheets helpers ----------

def open_sheets():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(GS_CRED_FILE, scopes=scopes)
    gc = gspread.authorize(creds)
    sh = gc.open_by_key(GS_SHEET_ID)
    return sh


def ensure_worksheet(sh, title: str, headers: list[str]):
    try:
        ws = sh.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=title, rows=1000, cols=max(15, len(headers)))
        ws.append_row(headers)
        return ws
    if not ws.get_all_values():
        ws.append_row(headers)
    return ws


def append_in_chunks(ws, rows: list, chunk_size: int = 500):
    for i in range(0, len(rows), chunk_size):
        ws.append_rows(rows[i:i + chunk_size], value_input_option="RAW")


def existing_message_ids(ws) -> set[int]:
    """Return set of message_ids already in the main sheet, parsed from message_link."""
    values = ws.get_all_values()
    ids = set()
    if len(values) < 2:
        return ids
    # message_link is column 5 (index 4), format: https://t.me/CHANNEL/12345
    for row in values[1:]:
        if len(row) < 5:
            continue
        link = row[4]
        m = re.search(r"/(\d+)$", link)
        if m:
            ids.add(int(m.group(1)))
    return ids


# ---------- State file ----------

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"last_message_id": 0}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, indent=2))


# ---------- Main runner ----------

async def run(mode: str):
    state = load_state()
    last_id = state.get("last_message_id", 0)

    min_id = last_id if mode == "incremental" else 0

    print(f"[{mode}] Connecting to Telegram as user...")
    client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
    await client.start()

    entity = await client.get_entity(CHANNEL)
    print(f"[{mode}] Channel: {getattr(entity, 'title', CHANNEL)} (id={entity.id})")

    sh = open_sheets()
    ws_main = ensure_worksheet(sh, GS_MAIN, MAIN_HEADERS)
    ws_skipped = ensure_worksheet(sh, GS_SKIPPED, SKIPPED_HEADERS)
    ws_log = ensure_worksheet(sh, GS_LOG, LOG_HEADERS)

    already = existing_message_ids(ws_main)
    print(f"[{mode}] Already in sheet: {len(already)} messages")

    rows_to_append: list[list] = []
    rows_skipped: list[list] = []
    counts = {"found": 0, "full": 0, "partial": 0, "skipped": 0, "new": 0}
    max_seen_id = last_id
    scanned = 0
    flush_interval = int(os.environ.get("FLUSH_INTERVAL", "100"))

    def flush() -> None:
        if rows_to_append:
            append_in_chunks(ws_main, rows_to_append)
            rows_to_append.clear()
        if rows_skipped:
            append_in_chunks(ws_skipped, rows_skipped)
            rows_skipped.clear()
        state["last_message_id"] = max_seen_id
        save_state(state)

    try:
        async for msg in client.iter_messages(entity, min_id=min_id, reverse=True):
            scanned += 1
            if scanned % 500 == 0:
                print(f"[{mode}] scanned={scanned} found={counts['found']} new={counts['new']} ...")
            if not msg.text:
                continue
            if HASHTAG not in msg.text:
                continue

            counts["found"] += 1
            max_seen_id = max(max_seen_id, msg.id)

            sender = await msg.get_sender() if msg.sender_id else None
            if isinstance(sender, User):
                tg_id = sender.id
                username = f"@{sender.username}" if sender.username else ""
                display = " ".join(p for p in [sender.first_name, sender.last_name] if p)
            elif isinstance(sender, Channel):
                tg_id = sender.id
                username = f"@{sender.username}" if sender.username else ""
                display = sender.title or ""
            else:
                tg_id = msg.sender_id or ""
                username = ""
                display = ""

            link = f"https://t.me/{CHANNEL}/{msg.id}"
            date_iso = msg.date.astimezone(timezone.utc).isoformat() if msg.date else ""

            if msg.id in already:
                continue  # dedup safety even in bootstrap

            try:
                parsed = parse_message(msg.text)
            except (anthropic.APIError, json.JSONDecodeError, ValueError) as e:
                counts["skipped"] += 1
                preview = msg.text[:200].replace("\n", " ")
                reason = f"AI analysis error: {type(e).__name__}: {e}"[:200]
                rows_skipped.append([tg_id, username, date_iso, link, reason, preview])
                print(f"[AI] Error on msg {msg.id}: {reason}", file=sys.stderr)
                continue

            if parsed is None:
                counts["skipped"] += 1
                preview = msg.text[:200].replace("\n", " ")
                rows_skipped.append([
                    tg_id, username, date_iso, link,
                    "not Анкета Мрійника format", preview,
                ])
                continue

            filled = count_filled(parsed)
            if filled == len(STEP_KEYS):
                counts["full"] += 1
            else:
                counts["partial"] += 1

            rows_to_append.append([
                tg_id, username, display, date_iso, link,
                *(parsed[k] for k in STEP_KEYS),
            ])
            counts["new"] += 1

            if scanned % flush_interval == 0:
                flush()

        flush()
        ws_log.append_row([
            datetime.now(timezone.utc).isoformat(),
            mode,
            counts["found"], counts["full"], counts["partial"],
            counts["skipped"], counts["new"],
        ])
    finally:
        flush()
        await client.disconnect()

    print(f"[{mode}] DONE — found={counts['found']} full={counts['full']} "
          f"partial={counts['partial']} skipped={counts['skipped']} "
          f"new_appended={counts['new']}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["bootstrap", "incremental"], required=True)
    args = parser.parse_args()
    asyncio.run(run(args.mode))


if __name__ == "__main__":
    main()
