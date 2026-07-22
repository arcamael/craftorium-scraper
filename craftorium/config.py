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

# ---------- Domain constants ----------
HASHTAG = "#знайомство"

# The 9 questionnaire fields, in post/document order.
STEP_KEYS = [
    "q1_name", "q2_superhero", "q3_holiday", "q4_sabbatical",
    "q5_million", "q6_auction", "q7_share", "q8_dream", "q9_billion",
]

# Aspiration-bearing answers that become discrete `dream_goals` graph nodes.
GOAL_KEYS = ["q4_sabbatical", "q5_million", "q8_dream", "q9_billion"]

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
