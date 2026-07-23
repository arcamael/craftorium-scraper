"""MongoDB access layer: client, typed collection accessors, and index setup.

Collections
-----------
messages      durable source of truth, _id = "{group_id}:{msg_id}"
users         _id = tg_user_id (spans groups)
topics        _id = ObjectId, one per (user, AI-clustered theme)
edges         explicit graph edges (rebuildable projection)
groups        registry of ingested groups
ingest_state  per-group ingest cursor
runs          run log (one row per pipeline execution)
"""

from datetime import datetime, timezone
from functools import lru_cache

from pymongo import ASCENDING, MongoClient
from pymongo.collection import Collection
from pymongo.database import Database

from craftorium import config


@lru_cache(maxsize=1)
def get_client() -> MongoClient:
    return MongoClient(config.require_mongo())


def get_db() -> Database:
    return get_client()[config.MONGODB_DB]


def messages() -> Collection:
    return get_db()["messages"]


def users() -> Collection:
    return get_db()["users"]


def topics() -> Collection:
    return get_db()["topics"]


def edges() -> Collection:
    return get_db()["edges"]


def groups() -> Collection:
    return get_db()["groups"]


def ingest_state() -> Collection:
    return get_db()["ingest_state"]


def runs() -> Collection:
    return get_db()["runs"]


def ensure_indexes() -> None:
    """Create all indexes. Idempotent — safe to call on every run."""
    messages().create_index([("sender_id", ASCENDING)])
    messages().create_index([("group_id", ASCENDING), ("msg_id", ASCENDING)])
    messages().create_index([("hashtags", ASCENDING)])
    messages().create_index([("date", ASCENDING)])
    messages().create_index([("reply_to_msg_id", ASCENDING)])

    users().create_index([("usernames", ASCENDING)])
    users().create_index([("groups", ASCENDING)])

    topics().create_index([("user_id", ASCENDING)])

    edges().create_index([("user_id", ASCENDING)])
    edges().create_index([("src", ASCENDING)])
    edges().create_index([("dst", ASCENDING)])


# ---------- ingest cursor ----------

def get_cursor(group_id: int) -> int:
    doc = ingest_state().find_one({"_id": group_id})
    return doc.get("last_msg_id", 0) if doc else 0


def set_cursor(group_id: int, last_msg_id: int) -> None:
    ingest_state().update_one(
        {"_id": group_id},
        {"$max": {"last_msg_id": last_msg_id},
         "$set": {"last_run_at": datetime.now(timezone.utc)}},
        upsert=True,
    )


def log_run(entry: dict) -> None:
    entry = {"at": datetime.now(timezone.utc), **entry}
    runs().insert_one(entry)


# ---------- group registry ----------

def register_group(group_id: int, username: str, title: str) -> None:
    groups().update_one(
        {"_id": group_id},
        {"$set": {"username": username, "title": title},
         "$setOnInsert": {"added_at": datetime.now(timezone.utc)}},
        upsert=True,
    )


def list_groups() -> list[dict]:
    return list(groups().find())


def resolve_group(name: str | None) -> dict | None:
    """Find a registered group by username (with or without @) or numeric id."""
    if name is None:
        allg = list_groups()
        return allg[0] if len(allg) == 1 else None
    name = name.lstrip("@")
    if name.lstrip("-").isdigit():
        return groups().find_one({"_id": int(name)})
    return groups().find_one({"username": name})
