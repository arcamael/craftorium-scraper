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

# Emoji anchors for "Анкета Мрійника" format.
# Order matters — these are sequential steps.
STEP_ANCHORS = [
    ("q1_name",       "✈"),
    ("q2_superhero",  "👁"),
    ("q3_holiday",    "📆"),
    ("q4_sabbatical", "↗"),
    ("q5_million",    "💰"),
    ("q6_auction",    "🍓"),
    ("q7_share",      "🎵"),
    ("q9_billion",    "☀"),
]

# Boilerplate to strip from each answer block.
STEP_HEADERS = [
    "Перша сходинка", "Друга сходинка", "Третя сходинка", "Четверта сходинка",
    "П'ята сходинка", "Пʼята сходинка", "Пята сходинка",
    "Сходинка шоста", "Шоста сходинка",
    "Сходинка сьома", "Сьома сходинка",
    "Сходинка дев'ята", "Сходинка девʼята", "Дев'ята сходинка", "Девʼята сходинка",
    "Анкета Мрійника",
]

# Original question texts — stripped if present so only answer remains.
QUESTION_TEXTS = [
    "Як мені би хотілося, щоб мене називали інші люди?",
    "На кого я схожий(схожа) із супергероїв?",
    "Моє улюблене свято?",
    "Як би в мене була оплачувальна  відпустка від праці на 3-6 місяців, як би я розвивався(розвивалася)?",
    "Як би в мене була оплачувальна відпустка від праці на 3-6 місяців, як би я розвивався(розвивалася)?",
    "Як би в мене було 1 000 000 доларів, що би я  купив(купила) в першу чергу?",
    "Як би в мене було 1 000 000 доларів, що би я купив(купила) в першу чергу?",
    "Як би була можливість прийняти участь у аукціоні, що би я виставив(виставила) на продаж?",
    "Чим я можу поділитися із людьми і отримав(отримала) би задоволення?",
    "Як би в мене було 1 000 000 000 доларів і купа вільного часу, чим би я займався(займалася)?",
]

MAIN_HEADERS = [
    "telegram_id", "username", "display_name", "message_date", "message_link",
    "q1_name", "q2_superhero", "q3_holiday", "q4_sabbatical",
    "q5_million", "q6_auction", "q7_share", "q9_billion",
]

SKIPPED_HEADERS = [
    "telegram_id", "username", "message_date", "message_link", "reason", "preview",
]

LOG_HEADERS = [
    "run_started_at", "mode", "found_total", "parsed_full",
    "parsed_partial", "skipped", "appended_new",
]

# ---------- Parsing logic ----------

def normalize(text: str) -> str:
    """Strip variation selector U+FE0F so ✈️ matches ✈, ☀️ matches ☀, etc."""
    return text.replace("\ufe0f", "")


STEP_NUMBERS = ["1", "2", "3", "4", "5", "6", "7", "9"]

# ---------- AI verification ----------

_AI_SYSTEM_PROMPT = """You verify Ukrainian-language survey responses for the "Анкета Мрійника" (Dreamer's Questionnaire) format.

The questionnaire's first three questions are:
1. "Як мені би хотілося, щоб мене називали інші люди?" — what name the person would like others to call them.
2. "На кого я схожий(схожа) із супергероїв?" — which superhero or fictional character the person resembles.
3. "Моє улюблене свято?" — the person's favorite holiday or celebration.

You will receive a forwarded message. The message often echoes the question text before each answer — ignore those echoes and look at what the user actually wrote as their response.

Decide whether the user's first three responses, in document order, ATTEMPT to address questions 1, 2, and 3 respectively. The responses do not need to be literal, complete, or even correct — they only need to be aimed at the right question:
- Q1: any name, nickname, or self-identifier counts.
- Q2: any character, figure, emotion, or trait the user compares themselves to counts (need not be a literal superhero).
- Q3: any holiday, festival, or special day counts.

Reply with one word: YES if all three responses target questions 1-3 in order, NO otherwise. No explanation."""

_ai_client: anthropic.Anthropic | None = None
_ai_cache: dict[str, bool] | None = None


def _get_ai_client() -> anthropic.Anthropic:
    global _ai_client
    if _ai_client is None:
        if not ANTHROPIC_API_KEY:
            raise RuntimeError("ANTHROPIC_API_KEY is not set in environment")
        _ai_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    return _ai_client


def _load_ai_cache() -> dict[str, bool]:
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


def _ai_verify_first_three(text: str) -> bool:
    """Ask Claude whether the first 3 answers in `text` correspond to questions 1-3. Cached on disk by content hash."""
    cache = _load_ai_cache()
    key = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if key in cache:
        return cache[key]

    try:
        response = _get_ai_client().messages.create(
            model=AI_MODEL,
            max_tokens=8,
            system=[{
                "type": "text",
                "text": _AI_SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }],
            messages=[{"role": "user", "content": text}],
        )
        verdict_text = next(
            (b.text for b in response.content if b.type == "text"), ""
        ).strip().upper()
        verdict = verdict_text.startswith("YES")
    except anthropic.APIError as e:
        print(f"[AI] API error: {e}; treating as match (structural fallback)", file=sys.stderr)
        return True

    cache[key] = verdict
    _save_ai_cache()
    return verdict


def is_anketa_mriynyka(text: str) -> bool:
    """Qualifies if has #знайомство AND AI confirms first 3 answers match questions 1-3."""
    if not text or HASHTAG not in text:
        return False
    return _ai_verify_first_three(text)


def parse_message(text: str) -> dict | None:
    """Return dict with q1..q9_billion fields, or None if not Анкета Мрійника."""
    if not is_anketa_mriynyka(text):
        return None

    text = normalize(text)

    # Build regex that splits on any anchor emoji.
    anchor_pattern = "|".join(re.escape(e) for _, e in STEP_ANCHORS)
    # Find positions of all anchors in order of appearance.
    positions = []
    for key, emoji in STEP_ANCHORS:
        idx = text.find(emoji)
        positions.append((idx, key))

    # Keep only anchors actually present, sort by position.
    positions = [(p, k) for p, k in positions if p != -1]
    positions.sort()

    result = {key: "" for key, _ in STEP_ANCHORS}

    for i, (start, key) in enumerate(positions):
        end = positions[i + 1][0] if i + 1 < len(positions) else len(text)
        block = text[start:end]
        # Remove the anchor emoji itself.
        emoji = dict(STEP_ANCHORS)[key]
        block = block.replace(emoji, "", 1)
        # Strip step headers.
        for header in STEP_HEADERS:
            block = block.replace(header, "")
        # Strip question texts.
        for q in QUESTION_TEXTS:
            block = block.replace(q, "")
        # Remove leading "1", "2" etc.
        block = re.sub(r"^\s*\d+\s*\)\s*", "", block.strip())
        # Remove hashtag lines.
        block = re.sub(r"#\S+", "", block)
        # Normalize whitespace.
        block = re.sub(r"\n{3,}", "\n\n", block).strip()
        result[key] = block

    return result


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
    # If exists but empty, add headers.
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

    # Min id for incremental: only messages with id > last_id.
    min_id = last_id if mode == "incremental" else 0

    print(f"[{mode}] Connecting to Telegram as user...")
    client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
    await client.start()

    entity = await client.get_entity(CHANNEL)
    print(f"[{mode}] Channel: {getattr(entity, 'title', CHANNEL)} (id={entity.id}")

    sh = open_sheets()
    ws_main = ensure_worksheet(sh, GS_MAIN, MAIN_HEADERS)
    ws_skipped = ensure_worksheet(sh, GS_SKIPPED, SKIPPED_HEADERS)
    ws_log = ensure_worksheet(sh, GS_LOG, LOG_HEADERS)

    already = existing_message_ids(ws_main)
    print(f"[{mode}] Already in sheet: {len(already)} messages")

    rows_to_append = []
    rows_skipped = []
    counts = {"found": 0, "full": 0, "partial": 0, "skipped": 0, "new": 0}
    max_seen_id = last_id
    scanned = 0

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

        # Build sender metadata.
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

        parsed = parse_message(msg.text)
        if parsed is None:
            counts["skipped"] += 1
            preview = msg.text[:200].replace("\n", " ")
            rows_skipped.append([
                tg_id, username, date_iso, link,
                "not Анкета Мрійника format", preview,
            ])
            continue

        filled = count_filled(parsed)
        if filled == len(STEP_ANCHORS):
            counts["full"] += 1
        else:
            counts["partial"] += 1

        rows_to_append.append([
            tg_id, username, display, date_iso, link,
            parsed["q1_name"], parsed["q2_superhero"], parsed["q3_holiday"],
            parsed["q4_sabbatical"], parsed["q5_million"], parsed["q6_auction"],
            parsed["q7_share"], parsed["q9_billion"],
        ])
        counts["new"] += 1

    # Batch append to reduce API calls.
    if rows_to_append:
        append_in_chunks(ws_main, rows_to_append)
    if rows_skipped:
        append_in_chunks(ws_skipped, rows_skipped)

    # Log the run.
    ws_log.append_row([
        datetime.now(timezone.utc).isoformat(),
        mode,
        counts["found"], counts["full"], counts["partial"],
        counts["skipped"], counts["new"],
    ])

    # Update state.
    state["last_message_id"] = max_seen_id
    save_state(state)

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