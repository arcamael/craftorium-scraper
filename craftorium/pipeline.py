"""The four pipeline stages: ingest → questionnaire → topics → graph.

Each stage is incremental and idempotent, driven by watermarks:
  ingest        per-group cursor in `ingest_state`
  questionnaire users lacking `questionnaire_src_id`
  topics        per-user `last_topic_at` timestamp
  graph         pure re-projection for touched users
"""

import re
from datetime import datetime, timezone

from pymongo import ReplaceOne, UpdateOne

from craftorium import config, db, graph
from craftorium.ai import questionnaire, queue, topics as topics_ai
from craftorium.telegram import (
    SenderResolver, build_message_doc, make_client,
)

_WORD_RE = re.compile(r"\w+", re.UNICODE)
# A questionnaire "point" marker like "0)", "1)", "5-1)" — used to spot numbered
# questionnaire posts that carry no routing hashtag (posted as thread replies, etc.).
_NUMBERED_RE = re.compile(r"\b\d(?:-\d)?\)")


# A self-introduction naming its own name field ("Ім'я", "звати", "називали") — used to
# separate real untagged questionnaires from ordinary numbered chatter (bot help, etc.).
_NAME_RE = re.compile(r"Ім['ʼ`я]|звати|називал", re.IGNORECASE)


def _looks_numbered(text: str) -> bool:
    """True if `text` has >=3 numbered point markers (0)/1)/5-1)…) — a questionnaire shape."""
    return bool(text) and len(_NUMBERED_RE.findall(text)) >= 3


def _now():
    return datetime.now(timezone.utc)


# ======================================================================
# Stage 1: ingest
# ======================================================================

async def ingest(group: dict, full: bool = False, limit: int | None = None) -> dict:
    """Pull messages from Telegram into `messages`, upsert `users` identity, advance cursor."""
    group_id = group["_id"]
    min_id = 0 if full else db.get_cursor(group_id)
    print(f"[ingest] {group.get('username') or group_id} min_id={min_id} "
          f"full={full} limit={limit}")

    client = make_client()
    await client.start()
    try:
        entity = await client.get_entity(group.get("username") or group_id)
        resolver = SenderResolver(client)
        await resolver.warm(entity)

        msg_ops: list[ReplaceOne] = []
        # sender_id -> {"usernames": set, "displays": set, "first": dt, "last": dt}
        user_acc: dict = {}
        max_seen = min_id
        scanned = new_msgs = 0

        def flush() -> None:
            nonlocal msg_ops
            if msg_ops:
                db.messages().bulk_write(msg_ops, ordered=False)
                msg_ops = []
            if user_acc:
                ops = []
                for sid, acc in user_acc.items():
                    ops.append(UpdateOne(
                        {"_id": sid},
                        {"$addToSet": {
                            "usernames": {"$each": sorted(u for u in acc["usernames"] if u)},
                            "display_names": {"$each": sorted(d for d in acc["displays"] if d)},
                            "groups": group_id,
                        },
                         "$min": {"first_seen": acc["first"]},
                         "$max": {"last_seen": acc["last"]}},
                        upsert=True,
                    ))
                if ops:
                    db.users().bulk_write(ops, ordered=False)
                user_acc.clear()
            if max_seen > min_id:
                db.set_cursor(group_id, max_seen)

        async for msg in client.iter_messages(entity, min_id=min_id, reverse=True):
            if limit is not None and scanned >= limit:
                break
            scanned += 1
            # Skip service messages (joins, pins, etc.) — they carry no user content.
            if getattr(msg, "action", None) is not None:
                continue
            if msg.id > max_seen:
                max_seen = msg.id

            sender_info = await resolver.resolve(msg.sender_id)
            doc = build_message_doc(group, msg, sender_info)
            msg_ops.append(ReplaceOne({"_id": doc["_id"]}, doc, upsert=True))
            new_msgs += 1

            sid = doc["sender_id"]
            if sid:
                acc = user_acc.setdefault(
                    sid, {"usernames": set(), "displays": set(),
                          "first": doc["date"], "last": doc["date"]})
                acc["usernames"].add(doc["username"])
                acc["displays"].add(doc["display_name"])
                if doc["date"]:
                    acc["first"] = min(acc["first"] or doc["date"], doc["date"])
                    acc["last"] = max(acc["last"] or doc["date"], doc["date"])

            if scanned % config.FLUSH_INTERVAL == 0:
                flush()
                print(f"[ingest] scanned={scanned} stored={new_msgs}")

        flush()
    finally:
        await client.disconnect()

    print(f"[ingest] DONE scanned={scanned} stored={new_msgs} cursor={db.get_cursor(group_id)}")
    return {"scanned": scanned, "stored": new_msgs}


# ======================================================================
# Stage 2: questionnaire
# ======================================================================

def _refresh_dream_goals(user_id) -> None:
    """Recompute dream_goals as the union across whatever formats the user has."""
    u = db.users().find_one({"_id": user_id},
                            {"questionnaire": 1, "questionnaire_adult": 1}) or {}
    goals = questionnaire.build_dream_goals(u.get("questionnaire"), u.get("questionnaire_adult"))
    db.users().update_one({"_id": user_id}, {"$set": {"dream_goals": goals}})


def _store_questionnaire(user_id, src_msg_id: str, answers: dict) -> None:
    db.users().update_one(
        {"_id": user_id},
        {"$set": {"questionnaire": answers,
                  "questionnaire_src_id": src_msg_id,
                  "questionnaire_updated_at": _now()}},
        upsert=True,
    )
    _refresh_dream_goals(user_id)


def _store_adult(user_id, src_msg_id: str, answers: dict) -> None:
    db.users().update_one(
        {"_id": user_id},
        {"$set": {"questionnaire_adult": answers,
                  "questionnaire_adult_src_id": src_msg_id,
                  "questionnaire_adult_updated_at": _now()}},
        upsert=True,
    )
    _refresh_dream_goals(user_id)


def _done_ids(field: str) -> set:
    return {u["_id"] for u in db.users().find({field: {"$exists": True}}, {"_id": 1})}


# Routing hashtags. Both formats are frequently mis-tagged, so each analyzer is fed a
# superset of the tags it "owns" and its own boolean verdict is the final arbiter:
#   - classic ("Анкета Мрійника") owns #знайомство / #мрійник
#   - adult   ("Анкета дорослого") owns #дорослий, but is also run on #знайомство /
#     #мрійник posts (adult-format questionnaires are routinely posted under those tags).
_CLASSIC_TAGS = frozenset({config.HASHTAG, "#мрійник"})
_ADULT_TAGS = frozenset({config.ADULT_HASHTAG, config.HASHTAG, "#мрійник"})
_ROUTING_TAGS = sorted(_CLASSIC_TAGS | _ADULT_TAGS)


def run_questionnaire(group_id: int | None = None, user_id=None) -> dict:
    """Extract both questionnaire formats for users that don't have them yet.

    A post is a *candidate* if it carries a routing hashtag OR is an untagged
    numbered-questionnaire post (a shape the old reply-thread scraper caught but a purely
    hashtag-driven query misses). Each candidate is offered to whichever analyzer(s) apply;
    the analyzer's own `is_anketa_*` verdict decides the format, so a mis-tagged post still
    lands in the right bucket. First positive match per (user, format) wins.
    """
    counts = {"analyzed": 0, "matched": 0, "adult_analyzed": 0, "adult_matched": 0,
              "deferred": 0}
    done = _done_ids("questionnaire_src_id")
    done_a = _done_ids("questionnaire_adult_src_id")
    if user_id is not None:
        done.discard(user_id)
        done_a.discard(user_id)

    def consider(sid, msg_id, text, *, classic: bool, adult: bool) -> None:
        if not sid or not text or (user_id is not None and sid != user_id):
            return
        if classic and sid not in done:
            counts["analyzed"] += 1
            try:
                answers = questionnaire.analyze(text)
                if answers:
                    _store_questionnaire(sid, msg_id, answers)
                    done.add(sid)
                    counts["matched"] += 1
            except queue.AIDeferred:
                counts["deferred"] += 1
        if adult and sid not in done_a:
            counts["adult_analyzed"] += 1
            try:
                answers = questionnaire.analyze_adult(text)
                if answers:
                    _store_adult(sid, msg_id, answers)
                    done_a.add(sid)
                    counts["adult_matched"] += 1
            except queue.AIDeferred:
                counts["deferred"] += 1

    def scope(q: dict) -> dict:
        if group_id is not None:
            q["group_id"] = group_id
        if user_id is not None:
            q["sender_id"] = user_id
        return q

    # Candidate 1: any routing-hashtag post, oldest first. Run each analyzer only where its
    # tags apply (so #дорослий posts aren't needlessly fed to the classic analyzer).
    for m in db.messages().find(scope({"hashtags": {"$in": _ROUTING_TAGS}})).sort("date", 1):
        tags = set(m.get("hashtags") or [])
        consider(m.get("sender_id"), m["_id"], m.get("text", ""),
                 classic=bool(tags & _CLASSIC_TAGS), adult=bool(tags & _ADULT_TAGS))

    # Candidate 2: untagged (or otherwise-tagged) numbered-questionnaire posts — recovers
    # questionnaires posted without a routing hashtag. Pre-filtered by a cheap `N)` regex,
    # then confirmed by `_looks_numbered` AND gated on being a thread reply (the anchor-reply
    # pattern the old scraper walked) or carrying an explicit name field — this keeps real
    # self-introductions while dropping ordinary numbered chatter. Both analyzers arbitrate.
    numbered_q = scope({"hashtags": {"$nin": _ROUTING_TAGS}, "text": {"$regex": r"\d\)"}})
    for m in db.messages().find(numbered_q).sort("date", 1):
        text = m.get("text", "")
        if _looks_numbered(text) and (
                m.get("reply_to_msg_id") is not None or _NAME_RE.search(text)):
            consider(m.get("sender_id"), m["_id"], text, classic=True, adult=True)

    # Candidate 3: reply-backfill — a #мрійник+#знайомство reply pointing at an untagged
    # parent that holds the actual questionnaire.
    reply_q = {"hashtags": {"$all": ["#мрійник", config.HASHTAG]},
               "reply_to_msg_id": {"$ne": None}}
    if group_id is not None:
        reply_q["group_id"] = group_id
    for r in db.messages().find(reply_q).sort("date", 1):
        parent = db.messages().find_one({"_id": f"{r['group_id']}:{r['reply_to_msg_id']}"})
        if parent and parent.get("text"):
            consider(parent.get("sender_id"), parent["_id"], parent["text"],
                     classic=True, adult=True)

    msg = (f"[questionnaire] mriynyk: analyzed={counts['analyzed']} matched={counts['matched']} "
           f"| dorosliy: analyzed={counts['adult_analyzed']} matched={counts['adult_matched']}")
    if counts["deferred"]:
        msg += f" | DEFERRED to offline queue: {counts['deferred']}"
    print(msg)
    return counts


# ======================================================================
# Stage 3: topics
# ======================================================================

def _is_substantive(text: str) -> bool:
    if not text:
        return False
    return len(text.strip()) >= 8 and len(_WORD_RE.findall(text)) >= 2


def _reply_context(msg: dict) -> str:
    rid = msg.get("reply_to_msg_id")
    if not rid:
        return ""
    parent = db.messages().find_one({"_id": f"{msg['group_id']}:{rid}"},
                                    {"text": 1, "username": 1, "display_name": 1})
    if not parent:
        return ""
    who = parent.get("username") or parent.get("display_name") or "?"
    return f"(reply to {who}: {parent.get('text', '')[:160]})"


def _target_user_ids(group_id, user_id) -> list:
    if user_id is not None:
        return [user_id]
    q = {}
    if group_id is not None:
        q["groups"] = group_id
    return [u["_id"] for u in db.users().find(q, {"_id": 1})]


def _apply_topic_update(user_id, group_id, upd: dict, msg_dates: dict,
                        existing_by_key: dict) -> dict:
    """Insert/update one topic doc from a cluster update; return the (refreshed) doc."""
    msg_ids = upd["message_ids"]
    dates = [msg_dates[m] for m in msg_ids if m in msg_dates]
    first_d = min(dates) if dates else None
    last_d = max(dates) if dates else None
    group_ids = sorted({m.split(":", 1)[0] for m in msg_ids})

    existing = existing_by_key.get(upd["topic_key"])
    if existing:
        set_fields = {"label": upd["label"], "summary": upd["summary"],
                      "model": config.TOPIC_MODEL, "updated_at": _now()}
        # Merge progress map key-by-key.
        for gid, p in upd["progress"].items():
            set_fields[f"progress.{gid}"] = p
        update = {
            "$set": set_fields,
            "$addToSet": {
                "message_ids": {"$each": msg_ids},
                "related_goal_ids": {"$each": upd["related_goal_ids"]},
                "group_ids": {"$each": group_ids},
            },
        }
        if first_d:
            update.setdefault("$min", {})["first_msg_date"] = first_d
        if last_d:
            update.setdefault("$max", {})["last_msg_date"] = last_d
        db.topics().update_one({"_id": existing["_id"]}, update)
        return db.topics().find_one({"_id": existing["_id"]})

    doc = {
        "user_id": user_id,
        "group_ids": group_ids,
        "label": upd["label"],
        "summary": upd["summary"],
        "ai_tags": [],
        "message_ids": msg_ids,
        "related_goal_ids": upd["related_goal_ids"],
        "progress": upd["progress"],
        "first_msg_date": first_d,
        "last_msg_date": last_d,
        "model": config.TOPIC_MODEL,
        "updated_at": _now(),
    }
    res = db.topics().insert_one(doc)
    doc["_id"] = res.inserted_id
    return doc


def run_topics(group_id: int | None = None, user_id=None, refresh: bool = False) -> dict:
    """Incrementally cluster each targeted user's new messages into topics.

    ``refresh=True`` re-clusters a user from scratch (drops existing topics and ignores
    the watermark) — use it after a user's dream_goals change so topics get re-linked.
    """
    counts = {"users": 0, "messages": 0, "topics_touched": 0, "deferred": 0}
    touched_users = []
    offline = config.offline()

    for uid in _target_user_ids(group_id, user_id):
        user = db.users().find_one({"_id": uid})
        if not user:
            continue

        if offline:
            # Offline path: one clustering call over the user's whole (capped) history,
            # replacing their topics on apply. Avoids the API path's cross-batch state,
            # which can't be reproduced deterministically for offline caching.
            all_msgs = [m for m in db.messages().find({"sender_id": uid}).sort("date", 1)
                        if _is_substantive(m.get("text", ""))][:config.TOPIC_MAX_MESSAGES]
            if not all_msgs:
                continue
            payload = [{"id": m["_id"], "text": m["text"], "context": _reply_context(m)}
                       for m in all_msgs]
            try:
                updates = topics_ai.cluster([], user.get("dream_goals", []), payload)
            except queue.AIDeferred:
                counts["deferred"] += 1
                continue
            db.topics().delete_many({"user_id": uid})
            msg_dates = {m["_id"]: m.get("date") for m in all_msgs}
            for upd in updates:
                _apply_topic_update(uid, group_id, upd, msg_dates, {})
                counts["topics_touched"] += 1
            dates = [m.get("date") for m in all_msgs if m.get("date")]
            db.users().update_one({"_id": uid},
                                  {"$set": {"last_topic_at": max(dates) if dates else None}})
            counts["users"] += 1
            counts["messages"] += len(all_msgs)
            touched_users.append(uid)
            continue

        # ---- API path: incremental, multi-batch ----
        if refresh:
            db.topics().delete_many({"user_id": uid})
        marker = None if refresh else user.get("last_topic_at")
        mq = {"sender_id": uid}
        if marker:
            mq["date"] = {"$gt": marker}
        new_msgs = [m for m in db.messages().find(mq).sort("date", 1)
                    if _is_substantive(m.get("text", ""))]
        new_msgs = new_msgs[:config.TOPIC_MAX_MESSAGES]
        if not new_msgs:
            continue

        dream_goals = user.get("dream_goals", [])
        existing_topics = list(db.topics().find({"user_id": uid}))
        existing_by_key = {str(t["_id"]): t for t in existing_topics}
        existing_payload = [{"topic_key": str(t["_id"]), "label": t.get("label", ""),
                             "summary": t.get("summary", "")} for t in existing_topics]

        msg_dates = {m["_id"]: m.get("date") for m in new_msgs}
        max_date = marker

        for i in range(0, len(new_msgs), config.TOPIC_BATCH_SIZE):
            batch = new_msgs[i:i + config.TOPIC_BATCH_SIZE]
            payload = [{"id": m["_id"], "text": m["text"], "context": _reply_context(m)}
                       for m in batch]
            updates = topics_ai.cluster(existing_payload, dream_goals, payload)
            for upd in updates:
                doc = _apply_topic_update(uid, group_id, upd, msg_dates, existing_by_key)
                # Make new/updated topic visible to subsequent batches by its real id.
                key = str(doc["_id"])
                existing_by_key[key] = doc
                if not any(p["topic_key"] == key for p in existing_payload):
                    existing_payload.append(
                        {"topic_key": key, "label": doc["label"], "summary": doc["summary"]})
                counts["topics_touched"] += 1
            for m in batch:
                if m.get("date") and (max_date is None or m["date"] > max_date):
                    max_date = m["date"]

        db.users().update_one({"_id": uid}, {"$set": {"last_topic_at": max_date}})
        counts["users"] += 1
        counts["messages"] += len(new_msgs)
        touched_users.append(uid)

    msg = (f"[topics] users={counts['users']} messages={counts['messages']} "
           f"topics_touched={counts['topics_touched']}")
    if counts["deferred"]:
        msg += f" | DEFERRED to offline queue: {counts['deferred']}"
    print(msg)
    counts["touched_users"] = touched_users
    return counts


# ======================================================================
# Stage 4: graph
# ======================================================================

def run_graph(group_id: int | None = None, user_id=None,
              user_ids: list | None = None) -> dict:
    if user_ids is None:
        user_ids = _target_user_ids(group_id, user_id)
    total = 0
    for uid in user_ids:
        total += graph.project_user(uid)
    print(f"[graph] users={len(user_ids)} edges={total}")
    return {"users": len(user_ids), "edges": total}


# ======================================================================
# Daily chain
# ======================================================================

async def run_daily(group_name: str | None = None, full: bool = False,
                    user_id=None) -> None:
    db.ensure_indexes()
    targets = [db.resolve_group(group_name)] if group_name else db.list_groups()
    targets = [g for g in targets if g]
    if not targets:
        raise RuntimeError("No groups registered. Run: python -m craftorium add-group ...")

    started = _now()
    totals = {"scanned": 0, "stored": 0}
    for g in targets:
        r = await ingest(g, full=full)
        totals["scanned"] += r["scanned"]
        totals["stored"] += r["stored"]

    for g in targets:
        run_questionnaire(group_id=g["_id"], user_id=user_id)

    touched: list = []
    for g in targets:
        tc = run_topics(group_id=g["_id"], user_id=user_id)
        touched.extend(tc["touched_users"])

    run_graph(user_ids=list(dict.fromkeys(touched)))

    db.log_run({
        "mode": "daily", "full": full,
        "groups": [g["_id"] for g in targets],
        "scanned": totals["scanned"], "stored": totals["stored"],
        "users_topic_touched": len(set(touched)),
        "duration_s": (_now() - started).total_seconds(),
    })
    print("[daily] DONE")
