"""Render a self-contained local HTML dashboard from the ingested data.

All charts are static SVG generated server-side — no JavaScript, no external
libraries, no network at runtime — so the page opens in any browser and works
offline. Native SVG <title> elements provide hover tooltips. The output contains
personal data (names, usernames), so keep it local / gitignored.
"""

import html
import math
import random
from datetime import datetime, timezone
from pathlib import Path

from craftorium import db, graph

_SEED = 7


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
    top_senders = [{"u": (r["u"] or str(r["_id"])).lstrip("@"), "n": r["n"]}
                   for r in db.messages().aggregate([
        {"$match": {"sender_id": {"$ne": None}}},
        {"$group": {"_id": "$sender_id", "n": {"$sum": 1}, "u": {"$last": "$username"}}},
        {"$sort": {"n": -1}}, {"$limit": 12}])]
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

    return {
        "group": grp.get("title", ""), "username": grp.get("username", ""),
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "range": [rng["min"].strftime("%Y-%m-%d"), rng["max"].strftime("%Y-%m-%d")],
        "active": active,
        "kpi": {"messages": db.messages().count_documents({}), "users": total_users,
                "q_classic": classic_only + both, "q_adult": adult_only + both,
                "months": len(monthly), "topics": db.topics().count_documents({})},
        "monthly": monthly, "top_senders": top_senders, "hashtags": hashtags,
        "coverage": {"classic_only": classic_only, "adult_only": adult_only,
                     "both": both, "with_q": classic_only + adult_only + both},
        "graph": gpreview,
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


def _hbars(data, label, val, color) -> str:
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
        s.append(f'<text x="{P["l"]-10}" y="{y+h/2+4:.1f}" text-anchor="end" class="blab">{_esc(disp)}</text>')
        s.append(f'<rect x="{P["l"]}" y="{y}" width="{w:.1f}" height="{h}" rx="4" fill="{color}">'
                 f'<title>{_esc(lab)}: {_fmt(val(d))}</title></rect>')
        s.append(f'<text x="{P["l"]+w+8:.1f}" y="{y+h/2+4:.1f}" class="val">{_fmt(val(d))}</text>')
    s.append("</svg>")
    return "".join(s)


def _coverage(cov) -> str:
    segs = [("Мрійника", cov["classic_only"], "var(--s1)"),
            ("Дорослого", cov["adult_only"], "var(--s2)"),
            ("Обидві", cov["both"], "var(--s3)")]
    tot = sum(v for _, v, _ in segs) or 1
    W, H, P = 440, 60, 10
    iw = W - 2 * P
    s = [_svg(W, H)]
    x = P
    for name, v, col in segs:
        w = v / tot * iw
        gap = 2 if x > P else 0
        s.append(f'<rect x="{x+gap:.1f}" y="16" width="{max(0,w-gap):.1f}" height="28" rx="4" fill="{col}">'
                 f'<title>{name}: {v}</title></rect>')
        if w > 26:
            s.append(f'<text x="{x+w/2:.1f}" y="34" text-anchor="middle" fill="var(--surface)" '
                     f'font-size="13" font-weight="700">{v}</text>')
        x += w
    s.append("</svg>")
    return "".join(s)


def _graph(g) -> str:
    if not g["nodes"]:
        return '<div class="empty">(немає даних — запустіть <code>topics</code>)</div>'
    rnd = random.Random(_SEED)
    W, H = 440, 340
    COL = {"user": "var(--s1)", "topic": "var(--s2)", "goal": "var(--s8)", "message": "var(--muted)"}
    R = {"user": 11, "topic": 8, "goal": 9, "message": 3}
    nodes = [dict(nid=nd["id"], type=nd["type"], label=nd.get("label", ""),
                  x=W/2 + (rnd.random()-.5)*180, y=H/2 + (rnd.random()-.5)*180, vx=0, vy=0)
             for nd in g["nodes"]]
    idx = {nd["nid"]: i for i, nd in enumerate(nodes)}
    links = [(idx[l["source"]], idx[l["target"]], l["type"])
             for l in g["links"] if l["source"] in idx and l["target"] in idx]
    for _ in range(420):
        for i in range(len(nodes)):
            for j in range(i + 1, len(nodes)):
                a, b = nodes[i], nodes[j]
                dx, dy = a["x"]-b["x"], a["y"]-b["y"]
                d2 = dx*dx + dy*dy or 1; d = math.sqrt(d2); f = 780/d2
                dx /= d; dy /= d
                a["vx"] += dx*f; a["vy"] += dy*f; b["vx"] -= dx*f; b["vy"] -= dy*f
        for si, ti, _t in links:
            a, b = nodes[si], nodes[ti]
            dx, dy = b["x"]-a["x"], b["y"]-a["y"]
            d = math.sqrt(dx*dx+dy*dy) or 1; f = (d-46)*0.02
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
</style></head><body>
<h1>Craftorium — огляд зібраних даних</h1>
<div class="sub">__SUB__</div>
<div class="kpis">__KPIS__</div>
<div class="card"><h2>Активність по місяцях (повідомлень/міс)</h2>__TIMELINE__</div>
<div class="grid2">
<div class="card"><h2>Найактивніші учасники</h2>__SENDERS__</div>
<div class="card"><h2>Хештеги (топ-14)</h2>__TAGS__</div>
</div>
<div class="grid2">
<div class="card"><h2>Покриття анкетами</h2>__COVERAGE__<div class="legend">__COVLEG__</div>
<div class="foot">З __ACTIVE__ активних учасників анкету заповнили лише __WITHQ__ — решта переважно спілкуються.</div></div>
<div class="card"><h2>Граф: мрії → теми → повідомлення __GUSER__</h2>__GRAPH__<div class="legend">__GLEG__</div></div>
</div>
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
            .replace("__SENDERS__", _hbars(d["top_senders"], lambda x: x["u"], lambda x: x["n"], "var(--s1)"))
            .replace("__TAGS__", _hbars(d["hashtags"], lambda x: x["t"], lambda x: x["n"], "var(--s2)"))
            .replace("__COVERAGE__", _coverage(d["coverage"]))
            .replace("__COVLEG__", covleg)
            .replace("__ACTIVE__", str(d["active"]))
            .replace("__WITHQ__", str(d["coverage"]["with_q"]))
            .replace("__GRAPH__", _graph(d["graph"]))
            .replace("__GLEG__", gleg)
            .replace("__GUSER__", guser))
    Path(out_path).write_text(page, encoding="utf-8")
    return d
