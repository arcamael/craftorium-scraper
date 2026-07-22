"""Deterministic projection of users/topics/messages into an explicit `edges` graph,
plus a node-link JSON export for the future visualization.

No AI here — edges are a pure, rebuildable function of the documents. Re-projecting a user
fully replaces that user's edges, so it is idempotent.

Node ref scheme (globally unique strings):
    user:<user_id>
    goal:<user_id>:<goal_id>
    topic:<topic_oid>
    message:<group_id:msg_id>

Edge types:
    participates_in  user   -> topic
    contains         topic  -> message
    advances         topic  -> goal      (weight = progress signal)
    mentions         message-> goal      (evidence of progress)
"""

from datetime import datetime, timezone

from craftorium import db


def user_node(user_id) -> str:
    return f"user:{user_id}"


def goal_node(user_id, goal_id: str) -> str:
    return f"goal:{user_id}:{goal_id}"


def topic_node(topic_id) -> str:
    return f"topic:{topic_id}"


def message_node(msg_id: str) -> str:
    return f"message:{msg_id}"


def _edge(user_id, src: str, dst: str, etype: str, weight: float = 1.0,
          evidence: list | None = None) -> dict:
    return {
        "_id": f"{etype}|{src}|{dst}",
        "user_id": user_id,
        "src": src,
        "dst": dst,
        "type": etype,
        "weight": weight,
        "evidence_msg_ids": evidence or [],
        "updated_at": datetime.now(timezone.utc),
    }


def build_edges(user: dict, topics: list[dict]) -> list[dict]:
    """Pure function: (user doc, its topics) -> list of edge docs."""
    uid = user["_id"]
    goal_ids = {g["goal_id"] for g in user.get("dream_goals", [])}
    edges: dict[str, dict] = {}

    def add(e: dict) -> None:
        edges[e["_id"]] = e  # dedup by deterministic _id

    for topic in topics:
        t_ref = topic_node(topic["_id"])
        add(_edge(uid, user_node(uid), t_ref, "participates_in"))

        for msg_id in topic.get("message_ids", []):
            add(_edge(uid, t_ref, message_node(msg_id), "contains"))

        progress = topic.get("progress", {})
        for goal_id in topic.get("related_goal_ids", []):
            if goal_id not in goal_ids:
                continue  # ignore goals the user doesn't actually have
            g_ref = goal_node(uid, goal_id)
            signal = float(progress.get(goal_id, {}).get("signal", 0.0))
            evidence = progress.get(goal_id, {}).get("evidence_msg_ids", [])
            add(_edge(uid, t_ref, g_ref, "advances", weight=signal, evidence=evidence))
            for ev in evidence:
                add(_edge(uid, message_node(ev), g_ref, "mentions", weight=signal))

    return list(edges.values())


def project_user(user_id) -> int:
    """Rebuild `edges` for one user from current docs. Returns edge count."""
    user = db.users().find_one({"_id": user_id})
    if not user:
        return 0
    topics = list(db.topics().find({"user_id": user_id}))
    edges = build_edges(user, topics)

    db.edges().delete_many({"user_id": user_id})
    if edges:
        db.edges().insert_many(edges)
    return len(edges)


def export_user(user_id) -> dict:
    """Node-link JSON ({nodes, links}) for one user — the generic graph-viz shape."""
    user = db.users().find_one({"_id": user_id})
    if not user:
        return {"nodes": [], "links": []}
    topics = {str(t["_id"]): t for t in db.topics().find({"user_id": user_id})}
    edges = list(db.edges().find({"user_id": user_id}))

    nodes: dict[str, dict] = {}

    def node(nid: str, ntype: str, label: str) -> None:
        nodes.setdefault(nid, {"id": nid, "type": ntype, "label": label})

    # user + goal nodes
    uname = (user.get("usernames") or [""])[0] or (user.get("display_names") or [""])[0]
    node(user_node(user_id), "user", uname or str(user_id))
    for g in user.get("dream_goals", []):
        node(goal_node(user_id, g["goal_id"]), "goal", g["text"][:80])

    # topic nodes
    for tid, t in topics.items():
        node(topic_node(t["_id"]), "topic", t.get("label", tid))

    # message nodes referenced by edges
    referenced_msgs = {
        e["dst"].split("message:", 1)[1] for e in edges if e["dst"].startswith("message:")
    } | {
        e["src"].split("message:", 1)[1] for e in edges if e["src"].startswith("message:")
    }
    if referenced_msgs:
        for m in db.messages().find({"_id": {"$in": list(referenced_msgs)}}):
            label = (m.get("text", "") or "")[:60].replace("\n", " ") or m["tg_link"]
            n = {"id": message_node(m["_id"]), "type": "message", "label": label,
                 "tg_link": m.get("tg_link", "")}
            nodes[n["id"]] = n

    links = [{"source": e["src"], "target": e["dst"], "type": e["type"],
              "weight": e.get("weight", 1.0)} for e in edges]
    return {"nodes": list(nodes.values()), "links": links}
