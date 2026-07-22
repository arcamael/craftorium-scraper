"""Command-line interface: `python -m craftorium <command>`."""

import argparse
import asyncio
import json
from pathlib import Path

from craftorium import config, dashboard, db, graph, pipeline
from craftorium.ai import queue, questionnaire, topics as topics_ai
from craftorium.telegram import make_client


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)


def _resolve_user(identifier):
    """Resolve @username / numeric id to a user _id, or None."""
    if identifier is None:
        return None
    s = str(identifier)
    if s.lstrip("-").isdigit():
        u = db.users().find_one({"_id": int(s)})
        return u["_id"] if u else int(s)
    handle = s if s.startswith("@") else f"@{s}"
    u = db.users().find_one({"usernames": handle})
    return u["_id"] if u else None


def _require_group(name):
    g = db.resolve_group(name)
    if not g:
        raise SystemExit(
            f"Group '{name}' not registered. Run: python -m craftorium add-group "
            f"--name {name or '<name>'} first (and list with `stats`)."
        )
    return g


# ---------- commands ----------

def cmd_init_db(_args) -> None:
    db.ensure_indexes()
    print(f"[init-db] indexes ensured on db '{config.MONGODB_DB}'")


async def _add_group(channel: str | None) -> None:
    channel = channel or config.CHANNEL
    if not channel:
        raise SystemExit("No channel given and TELEGRAM_CHANNEL is empty.")
    client = make_client()
    await client.start()
    try:
        entity = await client.get_entity(channel)
        username = getattr(entity, "username", "") or ""
        title = getattr(entity, "title", "") or ""
        db.register_group(entity.id, username, title)
        print(f"[add-group] registered id={entity.id} @{username} '{title}'")
    finally:
        await client.disconnect()


def cmd_add_group(args) -> None:
    db.ensure_indexes()
    asyncio.run(_add_group(args.channel))


def cmd_ingest(args) -> None:
    db.ensure_indexes()
    g = _require_group(args.group)
    asyncio.run(pipeline.ingest(g, full=args.full, limit=args.limit))


def cmd_questionnaire(args) -> None:
    g = db.resolve_group(args.group) if args.group else None
    pipeline.run_questionnaire(
        group_id=g["_id"] if g else None,
        user_id=_resolve_user(args.user),
    )


def cmd_topics(args) -> None:
    g = db.resolve_group(args.group) if args.group else None
    pipeline.run_topics(
        group_id=g["_id"] if g else None,
        user_id=_resolve_user(args.user),
        refresh=args.refresh,
    )


def cmd_graph(args) -> None:
    g = db.resolve_group(args.group) if args.group else None
    uid = _resolve_user(args.user)
    if args.html:
        if uid is None:
            raise SystemExit("--html requires --user")
        out = args.out or f"graph_{args.user.lstrip('@')}.html"
        info = dashboard.build_user_graph(uid, out)
        print(f"[graph] wrote {out}  ({info['nodes']} nodes, {info['goals']} goals, "
              f"{info['topics']} topics)")
        print(f"  open it in a browser:  file://{Path(out).resolve()}")
        return
    if args.export:
        if uid is None:
            raise SystemExit("--export requires --user")
        print(_json(graph.export_user(uid)))
        return
    pipeline.run_graph(group_id=g["_id"] if g else None, user_id=uid)


def cmd_daily(args) -> None:
    asyncio.run(pipeline.run_daily(
        group_name=args.group, full=args.full, user_id=_resolve_user(args.user)))


def cmd_profile(args) -> None:
    uid = _resolve_user(args.user)
    if uid is None:
        raise SystemExit(f"User '{args.user}' not found.")
    user = db.users().find_one({"_id": uid}) or {"_id": uid}
    topics = list(db.topics().find({"user_id": uid}))
    msg_count = db.messages().count_documents({"sender_id": uid})
    recent = list(db.messages().find({"sender_id": uid}).sort("date", -1).limit(args.messages))
    profile = {
        "user_id": uid,
        "usernames": user.get("usernames", []),
        "display_names": user.get("display_names", []),
        "groups": user.get("groups", []),
        "first_seen": user.get("first_seen"),
        "last_seen": user.get("last_seen"),
        "message_count": msg_count,
        "questionnaire": user.get("questionnaire"),
        "questionnaire_adult": user.get("questionnaire_adult"),
        "dream_goals": user.get("dream_goals", []),
        "topics": [
            {"label": t.get("label"), "summary": t.get("summary"),
             "related_goal_ids": t.get("related_goal_ids", []),
             "progress": t.get("progress", {}),
             "message_count": len(t.get("message_ids", [])),
             "message_ids": t.get("message_ids", [])}
            for t in topics
        ],
        "recent_messages": [
            {"link": m.get("tg_link"), "date": m.get("date"),
             "hashtags": m.get("hashtags", []),
             "text": (m.get("text", "") or "")[:200]}
            for m in recent
        ],
    }
    print(_json(profile))


def cmd_dashboard(args) -> None:
    d = dashboard.build(args.out)
    print(f"[dashboard] wrote {args.out}")
    print(f"  {d['kpi']['messages']} messages · {d['kpi']['users']} users · "
          f"{d['kpi']['q_classic']}+{d['kpi']['q_adult']} questionnaires · "
          f"graph: {len(d['graph']['nodes'])} nodes")
    print(f"  open it in a browser:  file://{Path(args.out).resolve()}")


def cmd_ai_status(_args) -> None:
    by_kind = queue.counts_by_kind()
    total = sum(by_kind.values())
    print(f"AI provider: {config.AI_PROVIDER}"
          f"{'  (no ANTHROPIC_API_KEY set)' if not config.ANTHROPIC_API_KEY else ''}")
    print(f"pending requests: {total}  {by_kind or ''}")
    print(f"  pending file: {config.AI_PENDING_FILE.resolve()}")
    print(f"  results file: {config.AI_RESULTS_FILE.resolve()}"
          f"  ({'present' if config.AI_RESULTS_FILE.exists() else 'not yet written'})")
    if total:
        print("\nnext: have Claude Code analyze the pending file into a results JSONL "
              "(one {\"kind\",\"key\",\"result\"} per line), then run: "
              "python -m craftorium import-results")


def cmd_import_results(args) -> None:
    if args.file:
        config.AI_RESULTS_FILE = Path(args.file)
    resolved: set = set()
    q = a = t = 0
    for r in queue.results():
        kind, key, result = r["kind"], r["key"], r.get("result")
        if kind in ("questionnaire", "adult"):
            questionnaire.cache_set(key, result)
            q += kind == "questionnaire"
            a += kind == "adult"
        elif kind == "topics":
            topics_ai.cache_set(key, result)
            t += 1
        else:
            continue
        resolved.add(key)
    remaining = queue.prune(resolved)
    print(f"[import-results] imported questionnaire={q} adult={a} topics={t} "
          f"| pending remaining={remaining}")
    print("next: re-run the same stage(s) — they will hit the cache and write to Mongo "
          "with no API calls.")


def cmd_stats(_args) -> None:
    stats = {
        "db": config.MONGODB_DB,
        "groups": [{"id": g["_id"], "username": g.get("username"),
                    "title": g.get("title"),
                    "cursor": db.get_cursor(g["_id"]),
                    "messages": db.messages().count_documents({"group_id": g["_id"]})}
                   for g in db.list_groups()],
        "totals": {
            "messages": db.messages().count_documents({}),
            "users": db.users().count_documents({}),
            "questionnaires": db.users().count_documents(
                {"questionnaire_src_id": {"$exists": True}}),
            "questionnaires_adult": db.users().count_documents(
                {"questionnaire_adult_src_id": {"$exists": True}}),
            "topics": db.topics().count_documents({}),
            "edges": db.edges().count_documents({}),
        },
    }
    print(_json(stats))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="craftorium")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="create indexes").set_defaults(func=cmd_init_db)

    ag = sub.add_parser("add-group", help="register a Telegram group")
    ag.add_argument("--name", dest="channel", default=None,
                    help="channel username/id (defaults to TELEGRAM_CHANNEL)")
    ag.set_defaults(func=cmd_add_group)

    ing = sub.add_parser("ingest", help="pull messages into MongoDB")
    ing.add_argument("--group", default=None)
    ing.add_argument("--full", action="store_true", help="ingest from the beginning")
    ing.add_argument("--limit", type=int, default=None)
    ing.set_defaults(func=cmd_ingest)

    q = sub.add_parser("questionnaire", help="extract Dreamer's Questionnaires")
    q.add_argument("--group", default=None)
    q.add_argument("--user", default=None)
    q.set_defaults(func=cmd_questionnaire)

    t = sub.add_parser("topics", help="AI-cluster user messages into topics")
    t.add_argument("--group", default=None)
    t.add_argument("--user", default=None)
    t.add_argument("--refresh", action="store_true",
                   help="re-cluster from scratch (drop existing topics, ignore watermark)")
    t.set_defaults(func=cmd_topics)

    gr = sub.add_parser("graph", help="rebuild edges, export JSON, or render a user's graph")
    gr.add_argument("--group", default=None)
    gr.add_argument("--user", default=None)
    gr.add_argument("--export", action="store_true", help="print node-link JSON for --user")
    gr.add_argument("--html", action="store_true",
                    help="render a labeled HTML graph page for --user")
    gr.add_argument("--out", default=None, help="output HTML path (with --html)")
    gr.set_defaults(func=cmd_graph)

    d = sub.add_parser("daily", help="run all four stages incrementally")
    d.add_argument("--group", default=None)
    d.add_argument("--user", default=None)
    d.add_argument("--full", action="store_true")
    d.set_defaults(func=cmd_daily)

    pr = sub.add_parser("profile", help="print a user's merged JSON profile")
    pr.add_argument("--user", required=True)
    pr.add_argument("--messages", type=int, default=20, help="recent messages to include")
    pr.set_defaults(func=cmd_profile)

    dash = sub.add_parser("dashboard", help="render the local HTML overview dashboard")
    dash.add_argument("--out", default="dashboard.html", help="output HTML path")
    dash.set_defaults(func=cmd_dashboard)

    sub.add_parser("ai-status", help="show AI provider + offline queue status").set_defaults(
        func=cmd_ai_status)

    ir = sub.add_parser("import-results", help="import offline AI results into the caches")
    ir.add_argument("--file", default=None, help="results JSONL (default: ai_results.jsonl)")
    ir.set_defaults(func=cmd_import_results)

    sub.add_parser("stats", help="print DB counts").set_defaults(func=cmd_stats)
    return p


def main() -> None:
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
