"""Render a self-contained local HTML dashboard from the ingested data.

All charts are static SVG generated server-side — no JavaScript, no external
libraries, no network at runtime — so the page opens in any browser and works
offline. Native SVG <title> elements provide hover tooltips.

The output contains personal data (names, usernames, message excerpts, questionnaire
answers), so it is always gitignored. It is published to GitHub Pages as a public static
page by the render step in CI — see "Publishing the dashboard" in the README.
"""

import html
import json
import math
import random
from datetime import datetime, timezone
from pathlib import Path

from craftorium import db, graph

_SEED = 7

# Geometry for the graphs shown in a dashboard card. Labels are always on, so the layout
# needs more room than the plain-dots one; the viewBox stays small enough that the SVG,
# scaled down to the card width, still renders the 12px labels legibly.
_CARD_GRAPH = {"W": 560, "H": 430, "labeled": True, "repel": 1500, "linklen": 72}


# ---------------- data ----------------

def _gather() -> dict:
    grp = db.list_groups()[0]
    rng = list(db.messages().aggregate([
        {"$match": {"date": {"$ne": None}}},
        {"$group": {"_id": None, "min": {"$min": "$date"}, "max": {"$max": "$date"}}}]))[0]
    monthly = [{"m": r["_id"], "n": r["n"]} for r in db.messages().aggregate([
        {"$match": {"date": {"$ne": None}}},
        {"$group": {"_id": {"$dateToString": {"format": "%Y-%m", "date": "$date"}}, "n": {"$sum": 1}}},
        {"$sort": {"_id": 1}}])]
    all_senders = [{"uid": str(r["_id"]),
                    "u": (r["u"] or str(r["_id"])).lstrip("@"),
                    "handle": r["u"] or str(r["_id"]),
                    "n": r["n"]}
                   for r in db.messages().aggregate([
        {"$match": {"sender_id": {"$ne": None}}},
        {"$group": {"_id": "$sender_id", "n": {"$sum": 1}, "u": {"$last": "$username"}}},
        {"$sort": {"n": -1}}])]
    hashtags = [{"t": r["_id"], "n": r["n"]} for r in db.messages().aggregate([
        {"$unwind": "$hashtags"},
        {"$group": {"_id": "$hashtags", "n": {"$sum": 1}}},
        {"$sort": {"n": -1}}, {"$limit": 14}])]
    both = db.users().count_documents(
        {"questionnaire_src_id": {"$exists": True}, "questionnaire_adult_src_id": {"$exists": True}})
    classic_only = db.users().count_documents(
        {"questionnaire_src_id": {"$exists": True}, "questionnaire_adult_src_id": {"$exists": False}})
    adult_only = db.users().count_documents(
        {"questionnaire_adult_src_id": {"$exists": True}, "questionnaire_src_id": {"$exists": False}})
    total_users = db.users().count_documents({})
    active = len(db.messages().distinct("sender_id"))

    # Showcase the best-connected user: most 'advances' (progress) edges, but keep the
    # graph readable by skipping anyone whose message fan is too dense.
    duid = None
    for r in db.edges().aggregate([{"$match": {"type": "advances"}},
                                   {"$group": {"_id": "$user_id", "n": {"$sum": 1}}},
                                   {"$sort": {"n": -1}}]):
        if db.messages().count_documents({"sender_id": r["_id"]}) <= 150:
            duid = r["_id"]
            break
    if duid is None:
        du = db.users().find_one({"last_topic_at": {"$exists": True}})
        duid = du["_id"] if du else None
    gpreview = {"nodes": [], "links": [], "user": None}
    if duid is not None:
        duser = db.users().find_one({"_id": duid})
        g = graph.export_user(duid)
        gpreview = {"nodes": g["nodes"], "links": g["links"],
                    "user": (duser.get("usernames") or [str(duid)])[0]}

    # Pre-render a compact graph for every member who has one (edges exist), so clicking
    # a member in the participants list can swap the graph panel with no runtime rendering.
    member_graphs = {}
    for guid in db.edges().distinct("user_id"):
        mg = graph.export_user(guid)
        if mg["nodes"]:
            member_graphs[str(guid)] = _graph(mg, **_CARD_GRAPH)

    # Drill-down data: posts per hashtag, and the users behind each coverage segment.
    hashtag_posts = {}
    for h in hashtags:
        tag = h["t"]
        hashtag_posts[tag] = [
            {"link": m.get("tg_link", ""),
             "user": m.get("username") or m.get("display_name") or "",
             "date": m["date"].strftime("%Y-%m-%d") if m.get("date") else "",
             "text": (m.get("text", "") or "")[:200].replace("\n", " ")}
            for m in db.messages().find(
                {"hashtags": tag},
                {"tg_link": 1, "username": 1, "display_name": 1, "date": 1, "text": 1}
            ).sort("date", -1)]

    # Every message of every member, so clicking a participant can list their posts.
    user_posts = {}
    for m in db.messages().find(
            {"sender_id": {"$ne": None}},
            {"sender_id": 1, "tg_link": 1, "date": 1, "text": 1}).sort("date", -1):
        user_posts.setdefault(str(m["sender_id"]), []).append(
            {"link": m.get("tg_link", ""),
             "date": m["date"].strftime("%Y-%m-%d") if m.get("date") else "",
             "text": (m.get("text", "") or "")[:200].replace("\n", " ")})

    def _qlink(src_id):
        if not src_id:
            return ""
        mm = db.messages().find_one({"_id": src_id}, {"tg_link": 1})
        return mm.get("tg_link", "") if mm else ""

    cov_cats = {
        "classic_only": ("Анкета Мрійника",
                         {"questionnaire_src_id": {"$exists": True},
                          "questionnaire_adult_src_id": {"$exists": False}}),
        "adult_only": ("Анкета дорослого",
                       {"questionnaire_adult_src_id": {"$exists": True},
                        "questionnaire_src_id": {"$exists": False}}),
        "both": ("Обидві анкети",
                 {"questionnaire_src_id": {"$exists": True},
                  "questionnaire_adult_src_id": {"$exists": True}}),
    }
    coverage_users = {}
    for k, (label, q) in cov_cats.items():
        rows = []
        for u in db.users().find(q):
            links = []
            if u.get("questionnaire_src_id"):
                links.append({"t": "Мрійника", "href": _qlink(u["questionnaire_src_id"])})
            if u.get("questionnaire_adult_src_id"):
                links.append({"t": "Дорослого", "href": _qlink(u["questionnaire_adult_src_id"])})
            rows.append({"user": (u.get("usernames") or [""])[0],
                         "display": (u.get("display_names") or [""])[0],
                         "links": links})
        coverage_users[k] = {"label": label, "users": rows}

    return {
        "group": grp.get("title", ""), "username": grp.get("username", ""),
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "range": [rng["min"].strftime("%Y-%m-%d"), rng["max"].strftime("%Y-%m-%d")],
        "active": active,
        "kpi": {"messages": db.messages().count_documents({}), "users": total_users,
                "q_classic": classic_only + both, "q_adult": adult_only + both,
                "months": len(monthly), "topics": db.topics().count_documents({})},
        "monthly": monthly, "all_senders": all_senders, "hashtags": hashtags,
        "member_graphs": member_graphs,
        "coverage": {"classic_only": classic_only, "adult_only": adult_only,
                     "both": both, "with_q": classic_only + adult_only + both},
        "graph": gpreview,
        "hashtag_posts": hashtag_posts,
        "user_posts": user_posts,
        "coverage_users": coverage_users,
    }


# ---------------- SVG helpers ----------------

def _fmt(n) -> str:
    return f"{int(n):,}".replace(",", " ")


def _esc(s) -> str:
    return html.escape(str(s))


def _svg(w, h) -> str:
    return f'<svg viewBox="0 0 {w} {h}" preserveAspectRatio="xMidYMid meet">'


def _timeline(monthly) -> str:
    W, H = 920, 240
    P = {"t": 12, "r": 16, "b": 30, "l": 46}
    iw, ih = W - P["l"] - P["r"], H - P["t"] - P["b"]
    mx = max(d["n"] for d in monthly)
    n = len(monthly)
    def X(i): return P["l"] + (i / (n - 1) * iw if n > 1 else iw / 2)
    def Y(v): return P["t"] + ih - (v / mx) * ih
    s = [_svg(W, H)]
    for i in range(5):
        v = round(mx * i / 4); yy = Y(v)
        s.append(f'<line x1="{P["l"]}" x2="{W-P["r"]}" y1="{yy:.1f}" y2="{yy:.1f}" stroke="var(--grid)"/>')
        s.append(f'<text x="{P["l"]-8}" y="{yy+4:.1f}" text-anchor="end" class="tick">{_fmt(v)}</text>')
    pts = [(X(i), Y(d["n"])) for i, d in enumerate(monthly)]
    line = "M" + " L".join(f"{x:.1f} {y:.1f}" for x, y in pts)
    area = f'M{X(0):.1f} {Y(0):.1f} ' + " ".join(f"L{x:.1f} {y:.1f}" for x, y in pts) + f' L{X(n-1):.1f} {Y(0):.1f} Z'
    s.append(f'<path d="{area}" fill="var(--s1)" fill-opacity="0.12"/>')
    s.append(f'<path d="{line}" fill="none" stroke="var(--s1)" stroke-width="2"/>')
    for i, d in enumerate(monthly):
        if d["m"].endswith("-01") or i == 0:
            s.append(f'<text x="{X(i):.1f}" y="{H-8}" text-anchor="middle" class="tick">{d["m"][:4]}</text>')
    for i, d in enumerate(monthly):
        s.append(f'<circle cx="{X(i):.1f}" cy="{Y(d["n"]):.1f}" r="6" fill="transparent">'
                 f'<title>{_esc(d["m"])}: {_fmt(d["n"])} повідомлень</title></circle>')
    s.append("</svg>")
    return "".join(s)


def _hbars(data, label, val, color, click_kind=None) -> str:
    W, rowH = 440, 26
    P = {"t": 6, "r": 58, "l": 152}
    H = P["t"] + 6 + len(data) * rowH
    mx = max(val(d) for d in data)
    iw = W - P["l"] - P["r"]
    s = [_svg(W, H)]
    for i, d in enumerate(data):
        y = P["t"] + i * rowH + 3; h = rowH - 9
        w = max(2, val(d) / mx * iw)
        lab = label(d)
        disp = lab if len(lab) <= 20 else lab[:19] + "…"
        # When clickable, a transparent full-row hit target carries the data attr.
        clk = f' data-key="{_esc(lab)}" class="clickable"' if click_kind else ""
        s.append(f'<text x="{P["l"]-10}" y="{y+h/2+4:.1f}" text-anchor="end" class="blab">{_esc(disp)}</text>')
        s.append(f'<rect x="{P["l"]}" y="{y}" width="{w:.1f}" height="{h}" rx="4" fill="{color}">'
                 f'<title>{_esc(lab)}: {_fmt(val(d))}</title></rect>')
        s.append(f'<text x="{P["l"]+w+8:.1f}" y="{y+h/2+4:.1f}" class="val">{_fmt(val(d))}</text>')
        if click_kind:
            s.append(f'<rect x="0" y="{P["t"]+i*rowH}" width="{W}" height="{rowH}" '
                     f'fill="transparent"{clk}><title>{_esc(lab)}: показати пости</title></rect>')
    s.append("</svg>")
    return "".join(s)


def _participants(senders) -> str:
    mx = max((s["n"] for s in senders), default=1)
    rows = []
    for s in senders:
        w = max(1.5, s["n"] / mx * 100)
        rows.append(
            f'<div class="prow" data-uid="{_esc(s["uid"])}" data-handle="{_esc(s["handle"])}" '
            f'title="показати граф учасника">'
            f'<span class="pn">{_esc(s["u"])}</span>'
            f'<span class="pbarwrap"><span class="pbar" style="width:{w:.1f}%"></span></span>'
            f'<span class="pv">{_fmt(s["n"])}</span></div>')
    return f'<div id="plist">{"".join(rows)}</div>'


def _coverage(cov) -> str:
    segs = [("classic_only", "Мрійника", cov["classic_only"], "var(--s1)"),
            ("adult_only", "Дорослого", cov["adult_only"], "var(--s2)"),
            ("both", "Обидві", cov["both"], "var(--s3)")]
    tot = sum(v for _, _, v, _ in segs) or 1
    W, H, P = 440, 60, 10
    iw = W - 2 * P
    s = [_svg(W, H)]
    x = P
    for key, name, v, col in segs:
        w = v / tot * iw
        gap = 2 if x > P else 0
        s.append(f'<rect x="{x+gap:.1f}" y="16" width="{max(0,w-gap):.1f}" height="28" rx="4" '
                 f'fill="{col}" data-cov="{key}" class="clickable">'
                 f'<title>{name}: {v} — показати учасників</title></rect>')
        if w > 26:
            s.append(f'<text x="{x+w/2:.1f}" y="34" text-anchor="middle" fill="var(--surface)" '
                     f'font-size="13" font-weight="700" pointer-events="none">{v}</text>')
        x += w
    s.append("</svg>")
    return "".join(s)


def _graph(g, W=440, H=340, labeled=False, repel=780, linklen=46) -> str:
    if not g["nodes"]:
        return '<div class="empty">(немає даних — запустіть <code>topics</code>)</div>'
    rnd = random.Random(_SEED)
    COL = {"user": "var(--s1)", "topic": "var(--s2)", "goal": "var(--s8)", "message": "var(--muted)"}
    R = {"user": 11, "topic": 8, "goal": 9, "message": 3}
    spread = min(W, H) * 0.5
    nodes = [dict(nid=nd["id"], type=nd["type"], label=nd.get("label", ""),
                  x=W/2 + (rnd.random()-.5)*spread, y=H/2 + (rnd.random()-.5)*spread, vx=0, vy=0)
             for nd in g["nodes"]]
    idx = {nd["nid"]: i for i, nd in enumerate(nodes)}
    links = [(idx[l["source"]], idx[l["target"]], l["type"])
             for l in g["links"] if l["source"] in idx and l["target"] in idx]
    for _ in range(460):
        for i in range(len(nodes)):
            for j in range(i + 1, len(nodes)):
                a, b = nodes[i], nodes[j]
                dx, dy = a["x"]-b["x"], a["y"]-b["y"]
                d2 = dx*dx + dy*dy or 1; d = math.sqrt(d2); f = repel/d2
                dx /= d; dy /= d
                a["vx"] += dx*f; a["vy"] += dy*f; b["vx"] -= dx*f; b["vy"] -= dy*f
        for si, ti, _t in links:
            a, b = nodes[si], nodes[ti]
            dx, dy = b["x"]-a["x"], b["y"]-a["y"]
            d = math.sqrt(dx*dx+dy*dy) or 1; f = (d-linklen)*0.02
            dx /= d; dy /= d
            a["vx"] += dx*f; a["vy"] += dy*f; b["vx"] -= dx*f; b["vy"] -= dy*f
        for nd in nodes:
            nd["vx"] += (W/2-nd["x"])*0.008; nd["vy"] += (H/2-nd["y"])*0.008
            nd["x"] += nd["vx"]*0.5; nd["y"] += nd["vy"]*0.5; nd["vx"] *= 0.85; nd["vy"] *= 0.85
            nd["x"] = min(W-12, max(12, nd["x"])); nd["y"] = min(H-12, max(12, nd["y"]))
    s = [_svg(W, H)]
    for si, ti, tp in links:
        a, b = nodes[si], nodes[ti]
        adv = tp == "advances"
        s.append(f'<line x1="{a["x"]:.1f}" y1="{a["y"]:.1f}" x2="{b["x"]:.1f}" y2="{b["y"]:.1f}" '
                 f'stroke="{"var(--s8)" if adv else "var(--axis)"}" stroke-width="{2 if adv else 1}" '
                 f'stroke-opacity="{0.9 if adv else 0.4}"/>')
    for nd in nodes:
        s.append(f'<circle cx="{nd["x"]:.1f}" cy="{nd["y"]:.1f}" r="{R.get(nd["type"],4)}" '
                 f'fill="{COL.get(nd["type"],"var(--muted)")}" stroke="var(--surface)" stroke-width="1.5">'
                 f'<title>{_esc(nd["type"])}: {_esc(nd["label"] or nd["nid"])}</title></circle>')
    if labeled:
        # Persistent labels on the meaningful nodes only (goal/topic/user); messages stay dots.
        cap = {"goal": 34, "topic": 30, "user": 24}
        placed = []  # (x0, y0, x1, y1) of labels already emitted, for collision checks

        def _free(box) -> bool:
            return not any(box[0] < p[2] and p[0] < box[2] and box[1] < p[3] and p[1] < box[3]
                           for p in placed)

        for nd in sorted(nodes, key=lambda n: n["y"]):
            if nd["type"] in cap and nd["label"]:
                lab = nd["label"]
                lab = lab if len(lab) <= cap[nd["type"]] else lab[:cap[nd["type"]] - 1] + "…"
                # A label sits to the right of its node, and flips to the left when it would
                # not fit there and the left side has more room — 6.9px/char at font-size 12
                # is a hair above the measured average width, so the estimate errs wide.
                w = len(lab) * 6.9
                gap = R.get(nd["type"], 4) + 4
                fits_right = nd["x"] + gap + w <= W
                flip = not fits_right and nd["x"] - gap > W - (nd["x"] + gap)
                # Labels sit at the node's height by default; when that box is taken, step
                # away in 15px increments (~one line), trying the other side of the node at
                # each step, until a free slot is found.
                y0 = nd["y"] + 4
                ly, lx = y0, nd["x"] - gap if flip else nd["x"] + gap
                for dy in (0, -15, 15, -30, 30, -45, 45, -60, 60, -75, 75):
                    cy = y0 + dy
                    if not 14 <= cy <= H - 4:
                        continue
                    for side in (flip, not flip):
                        cx = nd["x"] - gap if side else nd["x"] + gap
                        cx0 = cx - w if side else cx
                        if cx0 < 0 or cx0 + w > W:
                            continue
                        if _free((cx0, cy - 11, cx0 + w, cy + 4)):
                            ly, lx, flip = cy, cx, side
                            break
                    else:
                        continue
                    break
                anchor = 'text-anchor="end" ' if flip else ""
                x0 = lx - w if flip else lx
                placed.append((x0, ly - 11, x0 + w, ly + 4))
                s.append(
                    f'<text x="{lx:.1f}" y="{ly:.1f}" {anchor}'
                    f'font-size="12" fill="var(--ink)" paint-order="stroke" '
                    f'stroke="var(--surface)" stroke-width="3" stroke-linejoin="round" '
                    f'pointer-events="none">{_esc(lab)}</text>')
    s.append("</svg>")
    return "".join(s)


_PAGE = r"""<!DOCTYPE html><html lang="uk"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Craftorium — огляд даних</title><style>
:root{color-scheme:light dark;--plane:#f9f9f7;--surface:#fcfcfb;--ink:#0b0b0b;--ink2:#52514e;
--muted:#898781;--grid:#e1e0d9;--axis:#c3c2b7;--border:rgba(11,11,11,.10);
--s1:#2a78d6;--s2:#1baf7a;--s3:#eda100;--s8:#eb6834;}
@media(prefers-color-scheme:dark){:root:where(:not([data-theme=light])){--plane:#0d0d0d;--surface:#1a1a19;
--ink:#fff;--ink2:#c3c2b7;--muted:#898781;--grid:#2c2c2a;--axis:#383835;--border:rgba(255,255,255,.10);
--s1:#3987e5;--s2:#199e70;--s3:#c98500;--s8:#d95926;}}
:root[data-theme=dark]{--plane:#0d0d0d;--surface:#1a1a19;--ink:#fff;--ink2:#c3c2b7;--muted:#898781;
--grid:#2c2c2a;--axis:#383835;--border:rgba(255,255,255,.10);--s1:#3987e5;--s2:#199e70;--s3:#c98500;--s8:#d95926;}
*{box-sizing:border-box}body{margin:0;background:var(--plane);color:var(--ink);padding:28px;line-height:1.4;
font-family:system-ui,-apple-system,"Segoe UI",sans-serif}
h1{font-size:1.5rem;margin:0 0 2px}.sub{color:var(--ink2);font-size:.85rem;margin-bottom:22px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:16px 18px;margin-bottom:16px}
.card h2{font-size:.78rem;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);margin:0 0 14px;font-weight:600}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px}@media(max-width:820px){.grid2{grid-template-columns:1fr}}
.kpis{display:grid;grid-template-columns:repeat(6,1fr);gap:16px;margin-bottom:16px}
@media(max-width:820px){.kpis{grid-template-columns:repeat(2,1fr)}}
.kpi{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:14px 16px}
.kpi .v{font-size:1.9rem;font-weight:700;line-height:1}
.kpi .l{font-size:.72rem;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;margin-top:6px}
.legend{display:flex;gap:16px;flex-wrap:wrap;font-size:.8rem;color:var(--ink2);margin-top:10px}
.legend span{display:inline-flex;align-items:center;gap:6px}
.dot{width:10px;height:10px;border-radius:3px;display:inline-block}
svg{display:block;width:100%;height:auto;overflow:visible}
.tick{fill:var(--muted);font-size:11px}.val{fill:var(--ink);font-size:11px;font-variant-numeric:tabular-nums}
.blab{fill:var(--ink);font-size:12px}.foot{color:var(--muted);font-size:.75rem;margin-top:8px}
.empty{color:var(--muted);padding:40px;text-align:center}
circle:hover{filter:brightness(1.15)}rect:hover{filter:brightness(1.08)}
.clickable{cursor:pointer}
#cov-body,#tag-body,#up-body{max-height:460px;overflow-y:auto;display:flex;flex-direction:column;gap:3px}
.sep{border:0;height:50px;background:var(--axis);border-radius:3px;margin:26px 0 36px}
a.post{display:block;text-decoration:none;color:inherit;padding:8px 10px;border-radius:8px;border:1px solid var(--border)}
a.post:hover{background:var(--plane)}
.post-meta{display:block;font-size:.72rem;color:var(--muted);margin-bottom:2px;font-variant-numeric:tabular-nums}
.post-text{display:block;font-size:.85rem;color:var(--ink2)}
.covrow{display:flex;gap:10px;align-items:center;padding:7px 8px;border-bottom:1px solid var(--border);font-size:.85rem}
.covrow a{color:var(--s1);text-decoration:none;font-size:.78rem;white-space:nowrap}
.covrow a:hover{text-decoration:underline}
.hint{color:var(--muted);font-size:.85rem}
#plist{max-height:462px;overflow-y:auto;display:flex;flex-direction:column;gap:1px}
.prow{display:flex;align-items:center;gap:8px;padding:4px 6px;border-radius:6px;cursor:pointer;font-size:.82rem}
.prow:hover{background:var(--plane)}
.prow .pn{width:150px;flex:none;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.prow .pbarwrap{flex:1}
.prow .pbar{display:block;height:12px;background:var(--s1);border-radius:3px}
.prow .pv{width:48px;text-align:right;font-variant-numeric:tabular-nums;color:var(--ink2)}
</style></head><body>
<h1>Craftorium — огляд зібраних даних</h1>
<div class="sub">__SUB__</div>
<div class="kpis">__KPIS__</div>
<div class="card"><h2>Активність по місяцях (повідомлень/міс)</h2>__TIMELINE__</div>
<div class="grid2">
<div class="card"><h2>Анкети мрійника та дорослого</h2>__COVERAGE__<div class="legend">__COVLEG__</div>
<div class="foot">З __ACTIVE__ активних учасників анкету заповнили лише __WITHQ__ — решта переважно спілкуються.</div></div>
<div class="card"><h2 id="cov-h">Анкети — деталі</h2>
<div id="cov-body"><div class="hint">Клікніть сегмент у «Анкети мрійника та дорослого», щоб побачити список учасників.</div></div></div>
</div>
<hr class="sep">
<div class="grid2">
<div class="card"><h2>Хештеги (топ-14)</h2>__TAGS__</div>
<div class="card"><h2 id="tag-h">Хештеги — деталі</h2>
<div id="tag-body"><div class="hint">Клікніть стовпчик у «Хештеги», щоб побачити відповідні пости.</div></div></div>
</div>
<hr class="sep">
<div class="grid2">
<div class="card"><h2>Учасники <span style="color:var(--muted);font-weight:400;text-transform:none;letter-spacing:0">(клікніть, щоб побачити граф)</span></h2>__SENDERS__</div>
<div class="card"><h2 id="gh">Граф: мрії → теми → повідомлення __GUSER__</h2><div id="gbody">__GRAPH__</div><div class="legend">__GLEG__</div></div>
</div>
<div class="card"><h2 id="up-h">Повідомлення учасника</h2>
<div id="up-body"><div class="hint">Клікніть учасника у «Учасники», щоб побачити всі його повідомлення.</div></div></div>
<div id="mgraphs" hidden>__MGRAPHS__</div>
<script id="detail-data" type="application/json">__DETAIL__</script>
<script>
(function(){
  var D = JSON.parse(document.getElementById('detail-data').textContent);
  var tagH = document.getElementById('tag-h'), tagBody = document.getElementById('tag-body');
  var covH = document.getElementById('cov-h'), covBody = document.getElementById('cov-body');
  var upH = document.getElementById('up-h'), upBody = document.getElementById('up-body');
  function esc(s){return (s||'').replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
  function posts2html(posts, noUser){
    return posts.length ? posts.map(function(p){
      var meta = esc(p.date) + (noUser ? '' : ' · ' + esc(p.user));
      return '<a class="post" href="'+esc(p.link)+'" target="_blank" rel="noopener">'
        +'<span class="post-meta">'+meta+'</span>'
        +'<span class="post-text">'+esc(p.text)+'</span></a>';}).join('') : '<div class="hint">нема постів</div>';
  }
  function openTag(tag){
    var posts = (D.hashtag_posts||{})[tag] || [];
    tagH.textContent = tag + ' — ' + posts.length + ' постів';
    tagBody.innerHTML = posts2html(posts);
    tagH.scrollIntoView({behavior:'smooth',block:'nearest'});
  }
  function openCov(key){
    var info = (D.coverage_users||{})[key] || {label:key, users:[]};
    covH.textContent = info.label + ' — ' + info.users.length + ' учасників';
    covBody.innerHTML = info.users.length ? info.users.map(function(u){
      var links = (u.links||[]).map(function(l){return '<a href="'+esc(l.href)+'" target="_blank" rel="noopener">'+esc(l.t)+' ↗</a>';}).join(' · ');
      var name = esc(u.user||'') || esc(u.display||'—');
      var disp = (u.user && u.display) ? ' <span class="post-meta" style="display:inline">'+esc(u.display)+'</span>' : '';
      return '<div class="covrow"><span style="flex:1">'+name+disp+'</span>'+links+'</div>';}).join('') : '<div class="hint">нема</div>';
    covH.scrollIntoView({behavior:'smooth',block:'nearest'});
  }
  document.querySelectorAll('[data-key]').forEach(function(e){e.addEventListener('click',function(){openTag(e.getAttribute('data-key'));});});
  document.querySelectorAll('[data-cov]').forEach(function(e){e.addEventListener('click',function(){openCov(e.getAttribute('data-cov'));});});
  var gh=document.getElementById('gh'), gbody=document.getElementById('gbody'), mg=document.getElementById('mgraphs');
  function showMember(uid, handle){
    var name = (handle||'').replace(/^@/,'');
    var block = mg.querySelector('[data-uid="'+uid+'"]');
    gh.textContent = 'Граф: @' + name;
    gbody.innerHTML = block ? block.innerHTML
      : '<div class="empty">У @'+esc(name)+' ще немає графа — немає заповненої анкети або тем.</div>';
    var posts = (D.user_posts||{})[uid] || [];
    upH.textContent = 'Повідомлення @' + name + ' — ' + posts.length;
    upBody.innerHTML = posts2html(posts, true);
    gh.scrollIntoView({behavior:'smooth',block:'nearest'});
  }
  document.querySelectorAll('.prow').forEach(function(e){e.addEventListener('click',function(){
    showMember(e.getAttribute('data-uid'), e.getAttribute('data-handle'));});});
  var hsh = decodeURIComponent((location.hash||'').replace(/^#/,''));
  if(hsh.indexOf('tag=')===0) openTag(hsh.slice(4));
  else if(hsh.indexOf('cov=')===0) openCov(hsh.slice(4));
  else if(hsh.indexOf('member=')===0){var row=document.querySelector('.prow[data-uid="'+hsh.slice(7)+'"]');
    if(row) showMember(row.getAttribute('data-uid'), row.getAttribute('data-handle'));}
})();
</script>
</body></html>"""


def build(out_path) -> dict:
    """Render the dashboard to ``out_path``. Returns the gathered stats."""
    d = _gather()
    sub = (f'{_esc(d["group"])} · @{_esc(d["username"])} · {d["range"][0]} → {d["range"][1]} '
           f'· згенеровано {d["generated"]}')
    kpi_defs = [("messages", "повідомлень"), ("users", "учасників"),
                ("q_classic", "анкет мрійника"), ("q_adult", "анкет дорослого"),
                ("topics", "тем (AI)"), ("months", "активних місяців")]
    kpis = "".join(f'<div class="kpi"><div class="v">{_fmt(d["kpi"][k])}</div>'
                   f'<div class="l">{l}</div></div>' for k, l in kpi_defs)
    covleg = "".join(
        f'<span><i class="dot" style="background:{c}"></i>{n} · {v}</span>'
        for n, v, c in [("Мрійника", d["coverage"]["classic_only"], "var(--s1)"),
                        ("Дорослого", d["coverage"]["adult_only"], "var(--s2)"),
                        ("Обидві", d["coverage"]["both"], "var(--s3)")])
    gleg = "".join(f'<span><i class="dot" style="background:{c}"></i>{l}</span>'
                   for c, l in [("var(--s1)", "учасник"), ("var(--s2)", "тема"),
                                ("var(--s8)", "мрія"), ("var(--muted)", "повідомлення")]) + \
        '<span><i class="dot" style="background:var(--s8)"></i>грань «прогрес до мрії»</span>'
    guser = f'· @{_esc(d["graph"]["user"].lstrip("@"))}' if d["graph"]["user"] else ""

    page = (_PAGE
            .replace("__SUB__", sub)
            .replace("__KPIS__", kpis)
            .replace("__TIMELINE__", _timeline(d["monthly"]))
            .replace("__SENDERS__", _participants(d["all_senders"]))
            .replace("__TAGS__", _hbars(d["hashtags"], lambda x: x["t"], lambda x: x["n"], "var(--s2)", click_kind="tag"))
            .replace("__COVERAGE__", _coverage(d["coverage"]))
            .replace("__COVLEG__", covleg)
            .replace("__ACTIVE__", str(d["active"]))
            .replace("__WITHQ__", str(d["coverage"]["with_q"]))
            .replace("__GRAPH__", _graph(d["graph"], **_CARD_GRAPH))
            .replace("__MGRAPHS__", "".join(
                f'<div data-uid="{uid}">{svg}</div>' for uid, svg in d["member_graphs"].items()))
            .replace("__GLEG__", gleg)
            .replace("__GUSER__", guser)
            .replace("__DETAIL__", json.dumps(
                {"hashtag_posts": d["hashtag_posts"], "coverage_users": d["coverage_users"],
                 "user_posts": d["user_posts"]},
                ensure_ascii=False).replace("</", "<\\/")))
    Path(out_path).write_text(page, encoding="utf-8")
    return d


_USER_PAGE = r"""<!DOCTYPE html><html lang="uk"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Craftorium — граф __TITLE__</title><style>
:root{color-scheme:light dark;--plane:#f9f9f7;--surface:#fcfcfb;--ink:#0b0b0b;--ink2:#52514e;
--muted:#898781;--border:rgba(11,11,11,.10);--axis:#c3c2b7;
--s1:#2a78d6;--s2:#1baf7a;--s3:#eda100;--s8:#eb6834;}
@media(prefers-color-scheme:dark){:root:where(:not([data-theme=light])){--plane:#0d0d0d;--surface:#1a1a19;
--ink:#fff;--ink2:#c3c2b7;--muted:#898781;--border:rgba(255,255,255,.10);--axis:#383835;
--s1:#3987e5;--s2:#199e70;--s3:#c98500;--s8:#d95926;}}
:root[data-theme=dark]{--plane:#0d0d0d;--surface:#1a1a19;--ink:#fff;--ink2:#c3c2b7;--muted:#898781;
--border:rgba(255,255,255,.10);--axis:#383835;--s1:#3987e5;--s2:#199e70;--s3:#c98500;--s8:#d95926;}
*{box-sizing:border-box}body{margin:0;background:var(--plane);color:var(--ink);padding:28px;line-height:1.4;
font-family:system-ui,-apple-system,"Segoe UI",sans-serif}
h1{font-size:1.4rem;margin:0 0 2px}.sub{color:var(--ink2);font-size:.85rem;margin-bottom:20px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:16px 18px;margin-bottom:16px}
.card h2{font-size:.78rem;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);margin:0 0 12px;font-weight:600}
.legend{display:flex;gap:16px;flex-wrap:wrap;font-size:.8rem;color:var(--ink2);margin-top:10px}
.legend span{display:inline-flex;align-items:center;gap:6px}
.dot{width:10px;height:10px;border-radius:3px;display:inline-block}
svg{display:block;width:100%;height:auto;overflow:visible}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px}@media(max-width:760px){.grid2{grid-template-columns:1fr}}
.goal{padding:8px 0;border-bottom:1px solid var(--border);font-size:.9rem}
.goal .k{color:var(--s8);font-size:.72rem;text-transform:uppercase;letter-spacing:.04em}
.topic{padding:8px 0;border-bottom:1px solid var(--border)}
.topic .t{font-weight:600;font-size:.92rem}.topic .s{color:var(--ink2);font-size:.83rem}
.topic .m{color:var(--muted);font-size:.75rem;margin-top:2px}
.empty{color:var(--muted);padding:40px;text-align:center}
circle:hover{filter:brightness(1.15)}
</style></head><body>
<h1>Граф користувача __TITLE__</h1>
<div class="sub">__SUB__</div>
<div class="card"><h2>Мрії → теми → повідомлення</h2>__GRAPH__
<div class="legend">__GLEG__</div></div>
<div class="grid2">
<div class="card"><h2>Мрії (dream goals)</h2>__GOALS__</div>
<div class="card"><h2>Теми (AI)</h2>__TOPICS__</div>
</div>
</body></html>"""


def build_user_graph(user_id, out_path) -> dict:
    """Render a focused, labeled graph page for one user. Returns node/link counts."""
    user = db.users().find_one({"_id": user_id})
    if not user:
        raise ValueError(f"user {user_id} not found")
    g = graph.export_user(user_id)
    handle = (user.get("usernames") or [str(user_id)])[0]
    goals = user.get("dream_goals", [])
    topics = list(db.topics().find({"user_id": user_id}).sort("last_msg_date", 1))

    title = _esc(handle)
    sub = (f'{_esc((user.get("display_names") or [""])[0])} · '
           f'{len(goals)} мрій · {len(topics)} тем · '
           f'{db.messages().count_documents({"sender_id": user_id})} повідомлень')

    gleg = "".join(f'<span><i class="dot" style="background:{c}"></i>{l}</span>'
                   for c, l in [("var(--s1)", "учасник"), ("var(--s2)", "тема"),
                                ("var(--s8)", "мрія"), ("var(--muted)", "повідомлення")]) + \
        '<span><i class="dot" style="background:var(--s8)"></i>грань «прогрес до мрії»</span>'

    goals_html = "".join(
        f'<div class="goal"><span class="k">{_esc(gg["goal_id"])}</span><br>{_esc(gg["text"])}</div>'
        for gg in goals) or '<div class="empty">немає мрій (анкета не заповнена)</div>'

    def _topic_row(t):
        prog = t.get("progress", {})
        chips = ""
        for gid in t.get("related_goal_ids", []):
            sig = prog.get(gid, {}).get("signal")
            chips += (f' <span style="color:var(--s8)">→ {_esc(gid)}'
                      f'{f" ({sig:+.1f})" if isinstance(sig, (int, float)) else ""}</span>')
        return (f'<div class="topic"><div class="t">{_esc(t.get("label", ""))}</div>'
                f'<div class="s">{_esc(t.get("summary", ""))}</div>'
                f'<div class="m">{len(t.get("message_ids", []))} повідомлень{chips}</div></div>')

    topics_html = "".join(_topic_row(t) for t in topics) or \
        '<div class="empty">немає тем — запустіть <code>topics --user</code></div>'

    page = (_USER_PAGE
            .replace("__TITLE__", title)
            .replace("__SUB__", sub)
            .replace("__GRAPH__", _graph(g, W=940, H=640, labeled=True, repel=2600, linklen=95))
            .replace("__GLEG__", gleg)
            .replace("__GOALS__", goals_html)
            .replace("__TOPICS__", topics_html))
    Path(out_path).write_text(page, encoding="utf-8")
    return {"nodes": len(g["nodes"]), "links": len(g["links"]),
            "goals": len(goals), "topics": len(topics), "handle": handle}
