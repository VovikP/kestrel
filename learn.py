"""Kestrel learning: what actually happened to x402 issues, and what predicts a fixable bug.

  python learn.py fetch   # pull issues of the last DAYS with outcomes -> history.json
  python learn.py train   # fit model.json from history.json, print honest holdout metrics
  python learn.py lessons # text of the weekly "what I learned" report

Label: an in-stack issue is "actionable" if someone other than a maintainer opened a PR
linked to it in x402-foundation/x402 within 7 days, i.e. exactly the race we want to win.
Model: naive-Bayes log-odds over title words + a few structural features, no deps.
"""
import json
import math
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

BERLIN = ZoneInfo("Europe/Berlin")

HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY = os.path.join(HERE, "history.json")
MODEL = os.path.join(HERE, "model.json")
DAYS = 120
MAINTAINERS = {"phdargen", "mialbu", "CarsonRoscoe", "merl111", "lgalabru"}
STOP = set("a an the of to in on for and or is are be with without when not no by from as at it its "
           "this that should can does do x402 feature bug".split())

Q = """query($endCursor:String){repository(owner:"x402-foundation",name:"x402"){
 issues(first:50,after:$endCursor,orderBy:{field:CREATED_AT,direction:DESC}){
  pageInfo{hasNextPage endCursor}
  nodes{number title body createdAt author{login} closedAt state stateReason authorAssociation
   labels(first:10){nodes{name}}
   timelineItems(itemTypes:[CROSS_REFERENCED_EVENT,CONNECTED_EVENT],first:15){nodes{
    ... on CrossReferencedEvent{createdAt source{... on PullRequest{number url state createdAt author{login}}}}
    ... on ConnectedEvent{createdAt subject{... on PullRequest{number url state createdAt author{login}}}}}}}}}}"""


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def fetch():
    """Page newest-first until issues are older than DAYS; keep only what learning needs."""
    cutoff = datetime.now(timezone.utc).timestamp() - DAYS * 86400
    rows, cursor = [], None
    while True:
        args = ["gh", "api", "graphql", "-f", f"query={Q}"] + (["-f", f"endCursor={cursor}"] if cursor else [])
        out = subprocess.run(args, capture_output=True, text=True, encoding="utf-8")
        if out.returncode:
            raise RuntimeError(out.stderr[:300])
        page = json.loads(out.stdout)["data"]["repository"]["issues"]
        for n in page["nodes"]:
            if ts(n["createdAt"]).timestamp() < cutoff:
                page["pageInfo"]["hasNextPage"] = False
                break
            prs = []
            for e in n["timelineItems"]["nodes"]:
                pr = e.get("source") or e.get("subject") or {}
                if "/x402-foundation/x402/pull/" in pr.get("url", "") and pr.get("author"):
                    prs.append({"n": pr["number"], "state": pr["state"], "at": pr["createdAt"],
                                "by": pr["author"]["login"]})
            rows.append({"n": n["number"], "title": n["title"], "body": (n["body"] or "")[:4000],
                         "created": n["createdAt"], "closed": n["closedAt"], "reason": n["stateReason"],
                         "assoc": n["authorAssociation"], "author": (n["author"] or {}).get("login", ""), "labels": [l["name"] for l in n["labels"]["nodes"]],
                         "prs": prs})
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
    json.dump(rows, open(HISTORY, "w", encoding="utf-8"))
    return rows


def outside_prs(row):
    """PRs by someone else than maintainers, bots and the issue author, opened after the issue."""
    prs = [p for p in row["prs"] if p["by"] not in MAINTAINERS and "bot" not in p["by"].lower()
           and p["by"] != row.get("author") and p["at"] >= row["created"]]
    return sorted(prs, key=lambda p: p["at"])


def label(row, days=7):
    """1 if an outside PR appeared within `days` of the issue: the race we want to win."""
    prs = outside_prs(row)
    return 1 if prs and (ts(prs[0]["at"]) - ts(row["created"])).days < days else 0


def in_stack(row):
    from kestrel import NOT_CODE, OTHER_CHAIN
    return not OTHER_CHAIN.search(row["title"]) and not NOT_CODE.search(row["title"])


def features(title, body, labels=(), assoc=""):
    t = title.lower()
    words = {w for w in re.findall(r"[a-z@][a-z0-9_./@-]{2,}", t) if w not in STOP}
    f = {"w:" + w for w in words}
    if re.search(r"\[bug\]", t):
        f.add("s:bug_template")
    if re.search(r"(?:packages|src)/[\w./-]+\.ts|\.ts:\d+", body):
        f.add("s:points_at_ts_code")
    if "```" in body:
        f.add("s:code_block")
    if re.search(r"@x402/[\w-]+@?\s*v?\d+\.\d+", body):
        f.add("s:package_version")
    if re.search(r"steps to reproduce|repro|reproduc", body, re.I):
        f.add("s:repro")
    if len(body) > 3000:
        f.add("s:long_body")  # essays and proposals tend to be long
    f |= {"l:" + l for l in labels}
    if assoc:
        f.add("a:" + assoc)
    return f


def fit(rows, min_count=3):
    pos = sum(label(r) for r in rows)
    neg = len(rows) - pos
    cp, cn = Counter(), Counter()
    for r in rows:
        for f in features(r["title"], r["body"], r["labels"], r["assoc"]):
            (cp if label(r) else cn)[f] += 1
    w = {}
    for f in set(cp) | set(cn):
        if cp[f] + cn[f] < min_count:
            continue
        w[f] = math.log((cp[f] + 1) / (pos + 2)) - math.log((cn[f] + 1) / (neg + 2))
    return {"prior": math.log((pos + 1) / (neg + 1)), "w": w, "n": len(rows), "pos": pos}


def prob(model, f):
    z = model["prior"] + sum(model["w"].get(x, 0.0) for x in f)
    return 1 / (1 + math.exp(-max(-30, min(30, z))))


def evaluate(model, rows, thr):
    tp = fp = fn = 0
    for r in rows:
        p = prob(model, features(r["title"], r["body"], r["labels"], r["assoc"])) >= thr
        y = label(r)
        tp += p and y
        fp += p and not y
        fn += (not p) and y
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    return prec, rec, tp + fp


def pick_threshold(model, rows):
    """Highest-F1 threshold, but never alert on more than ~1 in 4 issues."""
    best = (0.0, 0.5)
    for thr in [i / 20 for i in range(2, 19)]:
        prec, rec, alerts = evaluate(model, rows, thr)
        if alerts > len(rows) / 4 or prec + rec == 0:
            continue
        f1 = 2 * prec * rec / (prec + rec)
        best = max(best, (f1, thr))
    return best[1]


def settled(rows, now):
    """Issues old enough (>= 7 days) that the race is over."""
    return [r for r in rows if (now - ts(r["created"])).days >= 7]


def rule_score(row):
    from kestrel import score
    return score({"title": row["title"], "body": row["body"],
                  "labels": {"nodes": [{"name": l} for l in row["labels"]]}})


def rules_eval(rows, t):
    tp = fp = 0
    for r in rows:
        p, y = rule_score(r) >= t, label(r)
        tp += p and y
        fp += p and not y
    pos = sum(map(label, rows))
    return (tp / (tp + fp) if tp + fp else 0.0), (tp / pos if pos else 0.0), tp + fp


def pick_rules_min(rows, max_per_day=1.0):
    """Lowest score threshold (= highest recall) whose alert rate stays within max_per_day."""
    days = max(1.0, (ts(rows[-1]["created"]) - ts(rows[0]["created"])).days)
    for t in range(1, 8):
        if rules_eval(rows, t)[2] / days <= max_per_day:
            return t
    return 7


def f1(p, r):
    return 2 * p * r / (p + r) if p + r else 0.0


def train():
    rows = json.load(open(HISTORY, encoding="utf-8"))
    rows = settled(sorted(filter(in_stack, rows), key=lambda r: r["created"]), datetime.now(timezone.utc))
    cut = int(len(rows) * 0.75)
    old, new = rows[:cut], rows[cut:]
    m = fit(old)
    thr = pick_threshold(m, old)
    prec, rec, alerts = evaluate(m, new, thr)
    t_old = pick_rules_min(old)
    rp, rr, ra = rules_eval(new, t_old)
    new_pos = sum(map(label, new))
    model = fit(rows)
    model["thr"] = pick_threshold(model, rows)
    model["rules_min"] = pick_rules_min(rows)
    # The word model takes over only when it honestly beats the rules on newer issues.
    model["use_model"] = new_pos >= 20 and f1(prec, rec) > f1(rp, rr)
    model["holdout"] = {"precision": round(prec, 2), "recall": round(rec, 2), "alerts": alerts, "issues": len(new),
                        "positives": new_pos, "base_rate": round(new_pos / max(1, len(new)), 2),
                        "rules": {"min": t_old, "precision": round(rp, 2), "recall": round(rr, 2), "alerts": ra}}
    model["trained"] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    json.dump(model, open(MODEL, "w", encoding="utf-8"), indent=0)
    return model


def lessons():
    rows = json.load(open(HISTORY, encoding="utf-8"))
    model = json.load(open(MODEL, encoding="utf-8"))
    now = datetime.now(timezone.utc)
    rows = [r for r in rows if in_stack(r)]
    won = [r for r in rows if label(r)]
    delays = sorted((ts(outside_prs(r)[0]["at"]) - ts(r["created"])).total_seconds() / 3600 for r in won)
    racers = Counter(outside_prs(r)[0]["by"] for r in won)
    by_hour = Counter(ts(r["created"]).astimezone(BERLIN).hour for r in won)
    top = sorted(model["w"].items(), key=lambda kv: -kv[1])
    good = [k for k, v in top if v > 0][:8]
    bad = [k for k, v in top[::-1] if v < 0][:6]
    h = model["holdout"]
    med = delays[len(delays) // 2] if delays else 0
    q1 = delays[len(delays) // 4] if delays else 0
    week = [r for r in rows if (now - ts(r["created"])).days < 7]
    lines = [
        f"🦅 Kestrel · чого я навчився ({model['trained']})",
        f"Історія: {model['n']} issues нашого стеку за {DAYS} днів, на {model['pos']} чужий PR був за 7 днів.",
        f"Перевірка на новіших {h['issues']} (гонок {h['positives']}, {h['base_rate']:.0%}): "
        f"правила ≥{h['rules']['min']} — влучність {h['rules']['precision']:.0%}, ловлю {h['rules']['recall']:.0%}; "
        f"модель слів — {h['precision']:.0%} / {h['recall']:.0%}.",
        f"Зараз працюю на: {'моделі слів' if model['use_model'] else 'правилах'}, поріг оцінки {model['rules_min']} "
        f"(не більше ~1 тривоги на день).",
        f"Гонка: перший чужий PR — медіана {med:.0f} год, найшвидша чверть — до {q1:.0f} год.",
        "Найшвидші: " + ", ".join(f"{a} ({c})" for a, c in racers.most_common(5)),
        "Пікові години появи «виграшних» issues (твій час): "
        + ", ".join(f"{hh}:00" for hh, _ in by_hour.most_common(3)),
        "Сигнали «буде PR»: " + ", ".join(g.split(":", 1)[1] for g in good),
        "Сигнали «пусте»: " + ", ".join(b.split(":", 1)[1] for b in bad),
        f"За тиждень нових issues нашого стеку: {len(week)}, уже з PR: {sum(1 for r in week if outside_prs(r))}.",
        "Код я сам не міняю; ідеї змін — лише як PR у VovikP/kestrel на твоє рішення.",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "train"
    if cmd == "fetch":
        print(f"fetched {len(fetch())} issues")
    elif cmd == "train":
        m = train()
        print(json.dumps({k: m[k] for k in ("n", "pos", "thr", "rules_min", "use_model", "holdout")},
                         ensure_ascii=False))
    elif cmd == "lessons":
        print(lessons())
