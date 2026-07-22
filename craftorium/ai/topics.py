"""Incremental AI clustering of a user's messages into semantic topics.

Given the user's existing topic labels, their dream-goals, and a batch of new messages
(each with reply context), Claude assigns every message to an existing or new topic and,
per topic, reports which dream-goals it relates to plus a progress signal with evidence.

Messages are passed to the model by *index* (0..n-1); this module maps indices back to the
durable message ids before returning, so callers only ever deal in real ids.
"""

import hashlib
import json

import anthropic

from craftorium import config
from craftorium.ai import queue

_SYSTEM_PROMPT = """You cluster a single Telegram user's messages into semantic TOPICS (recurring themes of what they talk about or do), for a system that tracks whether the user is taking steps toward their stated life dreams.

You receive:
- EXISTING TOPICS: topics already known for this user (each has a `topic_key`, label, summary). Reuse these when new messages fit them.
- DREAM GOALS: the user's aspirations (each has a `goal_id` and text).
- MESSAGES: a batch of the user's messages, each with an integer `index` and optional reply context.

Your job:
1. Assign every provided message index to exactly one topic — an EXISTING topic (reuse its exact `topic_key`) or a NEW topic (invent a short lowercase slug as `topic_key`, e.g. "woodworking", "family-plans").
2. For each topic you output, give a concise human `label` and an updated one-to-three sentence `summary` reflecting the user's involvement.
3. For each topic, list `related_goal_ids` — the subset of DREAM GOALS the topic is relevant to (may be empty).
4. For each related goal, add a `progress` entry: `signal` in [-1, 1] where 1 = the messages show the user actively taking concrete steps toward that dream, 0 = merely talking/relevant with no action, -1 = moving away from it; and `evidence_indices` = the message indices that justify the signal.

Only output topics that at least one provided message was assigned to. Keep `topic_key` stable for existing topics."""

_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "topics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic_key": {"type": "string"},
                    "label": {"type": "string"},
                    "summary": {"type": "string"},
                    "message_indices": {"type": "array", "items": {"type": "integer"}},
                    "related_goal_ids": {"type": "array", "items": {"type": "string"}},
                    "progress": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "goal_id": {"type": "string"},
                                "signal": {"type": "number"},
                                "evidence_indices": {"type": "array", "items": {"type": "integer"}},
                            },
                            "required": ["goal_id", "signal", "evidence_indices"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": [
                    "topic_key", "label", "summary", "message_indices",
                    "related_goal_ids", "progress",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["topics"],
    "additionalProperties": False,
}

_client: anthropic.Anthropic | None = None
_cache: dict | None = None


def _load_cache() -> dict:
    global _cache
    if _cache is None:
        _cache = (json.loads(config.TOPICS_CACHE_FILE.read_text(encoding="utf-8"))
                  if config.TOPICS_CACHE_FILE.exists() else {})
    return _cache


def cache_set(key: str, result) -> None:
    cache = _load_cache()
    cache[key] = result
    config.TOPICS_CACHE_FILE.write_text(
        json.dumps(cache, ensure_ascii=False), encoding="utf-8")


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        if not config.ANTHROPIC_API_KEY:
            raise RuntimeError("ANTHROPIC_API_KEY is not set in environment")
        _client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
    return _client


def _build_user_content(existing_topics: list[dict], dream_goals: list[dict],
                        messages: list[dict]) -> str:
    et = [{"topic_key": t["topic_key"], "label": t.get("label", ""),
           "summary": t.get("summary", "")} for t in existing_topics]
    dg = [{"goal_id": g["goal_id"], "text": g["text"]} for g in dream_goals]
    msgs = [{"index": i, "text": m["text"], "reply_context": m.get("context", "")}
            for i, m in enumerate(messages)]
    return (
        "EXISTING TOPICS:\n" + json.dumps(et, ensure_ascii=False)
        + "\n\nDREAM GOALS:\n" + json.dumps(dg, ensure_ascii=False)
        + "\n\nMESSAGES:\n" + json.dumps(msgs, ensure_ascii=False)
    )


def cluster(existing_topics: list[dict], dream_goals: list[dict],
            messages: list[dict]) -> list[dict]:
    """Cluster ``messages`` (each: {id, text, context}) into topic updates.

    Returns a list of topic-update dicts with indices already mapped to message ids::

        {topic_key, label, summary, message_ids: [...],
         related_goal_ids: [...],
         progress: {goal_id: {signal: float, evidence_msg_ids: [...]}}}
    """
    if not messages:
        return []

    content = _build_user_content(existing_topics, dream_goals, messages)
    key = hashlib.sha256(content.encode("utf-8")).hexdigest()
    cache = _load_cache()
    if key in cache:
        return cache[key]

    if config.offline():
        # Offline results reference message ids directly (no index mapping needed).
        queue.defer("topics", key, {
            "existing_topics": existing_topics,
            "dream_goals": dream_goals,
            "messages": [{"id": m["id"], "text": m["text"], "context": m.get("context", "")}
                         for m in messages],
        })  # raises AIDeferred

    response = _get_client().messages.create(
        model=config.TOPIC_MODEL,
        max_tokens=8192,
        system=[{"type": "text", "text": _SYSTEM_PROMPT,
                 "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": content}],
        output_config={"format": {"type": "json_schema", "schema": _OUTPUT_SCHEMA}},
    )
    text_block = next((b.text for b in response.content if b.type == "text"), "")
    parsed = json.loads(text_block)

    n = len(messages)

    def ids_for(indices) -> list[str]:
        # Map model-provided indices to durable ids, dropping anything out of range.
        return [messages[i]["id"] for i in indices if isinstance(i, int) and 0 <= i < n]

    updates = []
    for t in parsed.get("topics", []):
        progress = {}
        for p in t.get("progress", []):
            progress[p["goal_id"]] = {
                "signal": float(p.get("signal", 0)),
                "evidence_msg_ids": ids_for(p.get("evidence_indices", [])),
            }
        updates.append({
            "topic_key": t["topic_key"],
            "label": t.get("label", ""),
            "summary": t.get("summary", ""),
            "message_ids": ids_for(t.get("message_indices", [])),
            "related_goal_ids": list(t.get("related_goal_ids", [])),
            "progress": progress,
        })
    cache_set(key, updates)
    return updates
