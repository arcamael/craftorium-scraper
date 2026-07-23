"""Central configuration, loaded from environment / .env."""

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# ---------- Telegram ----------
API_ID = int(os.environ["TELEGRAM_API_ID"])
API_HASH = os.environ["TELEGRAM_API_HASH"]
# Default channel used by `add-group --name craftorium` when no --channel is given.
CHANNEL = os.environ.get("TELEGRAM_CHANNEL", "")
SESSION_NAME = os.environ.get("TG_SESSION_NAME", "craftorium_session")

# ---------- MongoDB ----------
MONGODB_URI = os.environ.get("MONGODB_URI", "")
MONGODB_DB = os.environ.get("MONGODB_DB", "craftorium")

# ---------- Anthropic ----------
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
AI_MODEL = os.environ.get("AI_MODEL", "claude-haiku-4-5")
# Topic clustering is a harder task than questionnaire extraction; allow a stronger model.
TOPIC_MODEL = os.environ.get("TOPIC_MODEL", os.environ.get("AI_MODEL", "claude-sonnet-5"))
AI_CACHE_FILE = Path(os.environ.get("AI_CACHE_FILE", "ai_verdict_cache.json"))
TOPICS_CACHE_FILE = Path(os.environ.get("TOPICS_CACHE_FILE", "topics_cache.json"))

# AI provider:
#   "api"     — call the Anthropic API (needs ANTHROPIC_API_KEY). Used by the daily cron.
#   "offline" — defer AI work to a local queue for Claude Code to analyze (no API, no cost).
# Defaults to offline when no key is set, so the API is never hit unless explicitly enabled.
AI_PROVIDER = os.environ.get("AI_PROVIDER", "api" if ANTHROPIC_API_KEY else "offline")
AI_PENDING_FILE = Path(os.environ.get("AI_PENDING_FILE", "ai_pending.jsonl"))
AI_RESULTS_FILE = Path(os.environ.get("AI_RESULTS_FILE", "ai_results.jsonl"))


def offline() -> bool:
    return AI_PROVIDER == "offline" or not ANTHROPIC_API_KEY

# ---------- Domain constants ----------
HASHTAG = "#знайомство"
ADULT_HASHTAG = "#дорослий"

# ----- Classic "Анкета Мрійника" (Dreamer's Questionnaire) -----
# The 9 questionnaire fields, in post/document order.
STEP_KEYS = [
    "q1_name", "q2_superhero", "q3_holiday", "q4_sabbatical",
    "q5_million", "q6_auction", "q7_share", "q8_dream", "q9_billion",
]

# Aspiration-bearing answers that become discrete `dream_goals` graph nodes.
GOAL_KEYS = ["q4_sabbatical", "q5_million", "q8_dream", "q9_billion"]

# ----- "Анкета дорослого" (numbered adult questionnaire, tagged #дорослий) -----
# Fields 0-9 (+ 5-1) in post order.
ADULT_STEP_KEYS = [
    "a0_name", "a1_superpower", "a2_birthdate", "a3_improve", "a4_buy",
    "a5_sell", "a5_1_gift", "a6_material_goal", "a7_social_goal", "a9_spiritual_goal",
]

# Aspiration-bearing adult answers that become `dream_goals` nodes.
ADULT_GOAL_KEYS = [
    "a3_improve", "a4_buy", "a6_material_goal", "a7_social_goal", "a9_spiritual_goal",
]

# Batching / pacing knobs.
FLUSH_INTERVAL = int(os.environ.get("FLUSH_INTERVAL", "200"))
# Max messages fed to Claude in one topic-clustering call.
TOPIC_BATCH_SIZE = int(os.environ.get("TOPIC_BATCH_SIZE", "60"))
# Cap on how many new messages a single topics run will cluster per user (cost guard).
TOPIC_MAX_MESSAGES = int(os.environ.get("TOPIC_MAX_MESSAGES", "300"))


def require_mongo() -> str:
    if not MONGODB_URI:
        raise RuntimeError(
            "MONGODB_URI is not set. Add your MongoDB Atlas connection string to .env, e.g.\n"
            "  MONGODB_URI=mongodb+srv://user:pass@cluster.xxxx.mongodb.net/?retryWrites=true&w=majority"
        )
    return MONGODB_URI
