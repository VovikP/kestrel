"""Kestrel pulse: weekly health and adoption numbers for the x402 project.

  python pulse.py         # write pulse/<date>.json and print the Telegram text
  python pulse.py --text  # only print the text of the latest pulse file
Numbers come from the GitHub API (via gh) and the public npm downloads API.
"""
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "pulse")
REPO = "x402-foundation/x402"
MAINTAINERS = {"phdargen", "mialbu", "CarsonRoscoe", "merl111", "lgalabru"}
PACKAGES = ["@x402/core", "@x402/evm", "@x402/fetch", "@x402/express", "@x402/hono", "@x402/next",
            "@x402/mcp", "@x402/axios", "x402", "x402-fetch", "x402-express"]


def gh(*args):
    out = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    if out.returncode:
        raise RuntimeError(out.stderr.strip()[:300])
    return json.loads(out.stdout)


def count(q):
    return gh("api", "-X", "GET", "search/issues", "-f", f"q=repo:{REPO} {q}", "-f", "per_page=1")["total_count"]


def median(xs):
    xs = sorted(xs)
    return round(xs[len(xs) // 2], 1) if xs else None


PR_Q = """query($q:String!,$endCursor:String){search(query:$q,type:ISSUE,first:100,after:$endCursor){
 pageInfo{hasNextPage endCursor} nodes{... on PullRequest{number author{login __typename} createdAt mergedAt}}}}"""


def merged_since(day):
    rows = []
    out = subprocess.run(["gh", "api", "graphql", "--paginate", "-f", f"query={PR_Q}",
                          "-f", f"q=repo:{REPO} is:pr is:merged merged:>={day}", "--jq", ".data.search.nodes[]"],
                         capture_output=True, text=True, encoding="utf-8")
    for line in out.stdout.splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def npm_week(pkg):
    """(last 7 days, previous 7 days) downloads."""
    url = f"https://api.npmjs.org/downloads/range/last-month/{pkg.replace('/', '%2F')}"
    days = json.load(urllib.request.urlopen(url, timeout=30)).get("downloads", [])
    vals = [d["downloads"] for d in days]
    return sum(vals[-7:]), sum(vals[-14:-7])


def collect():
    now = datetime.now(timezone.utc)
    week = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    merged = merged_since(week)
    human = [m for m in merged if m["author"] and m["author"]["__typename"] != "Bot"
             and "bot" not in m["author"]["login"].lower()]
    outside = [m for m in human if m["author"]["login"] not in MAINTAINERS]
    hours = lambda m: (datetime.fromisoformat(m["mergedAt"].replace("Z", "+00:00"))
                       - datetime.fromisoformat(m["createdAt"].replace("Z", "+00:00"))).total_seconds() / 3600
    hot = gh("api", "-X", "GET", "search/issues", "-f", f"q=repo:{REPO} is:issue is:open updated:>={week}",
             "-f", "sort=comments", "-f", "order=desc", "-f", "per_page=5")["items"]
    releases = [r for r in gh("api", f"repos/{REPO}/releases?per_page=30") if r["published_at"] >= week]
    npm = {}
    for p in PACKAGES:
        try:
            npm[p] = npm_week(p)
        except Exception as e:  # a missing package must not kill the pulse
            npm[p] = (None, None)
            print(f"npm {p}: {e}", file=sys.stderr)
    return {
        "date": now.strftime("%Y-%m-%d"),
        "repo": {
            "open_issues": count("is:issue is:open"),
            "open_prs": count("is:pr is:open"),
            "prs_older_60d": count(f"is:pr is:open created:<{(now - timedelta(days=60)).strftime('%Y-%m-%d')}"),
            "new_issues_7d": count(f"is:issue created:>={week}"),
            "closed_unmerged_7d": count(f"is:pr is:closed is:unmerged closed:>={week}"),
            "merged_7d": len(merged), "merged_human_7d": len(human), "merged_outside_7d": len(outside),
            "outside_authors_7d": len({m["author"]["login"] for m in outside}),
            "median_merge_h_outside": median([hours(m) for m in outside]),
            "median_merge_h_maint": median([hours(m) for m in human if m not in outside]),
        },
        "hot": [{"n": i["number"], "title": i["title"][:120], "comments": i["comments"]} for i in hot],
        "releases": [r["tag_name"] for r in releases],
        "npm": npm,
    }


def pct(a, b):
    return f"{(a - b) / b * 100:+.0f}%" if a is not None and b else "н/д"


def text(p, prev=None):
    r = p["repo"]
    lines = [f"🦅 Kestrel · пульс x402 ({p['date']})",
             f"Репо: відкрито {r['open_issues']} issues і {r['open_prs']} PR ({r['prs_older_60d']} старші 60 днів); "
             f"за тиждень нових issues {r['new_issues_7d']}.",
             f"Злито за тиждень: {r['merged_7d']} (людьми {r['merged_human_7d']}, зовнішніми {r['merged_outside_7d']} "
             f"від {r['outside_authors_7d']} авторів); закрито без злиття {r['closed_unmerged_7d']}.",
             f"Медіана до злиття: зовнішні {r['median_merge_h_outside']} год, мейнтейнери {r['median_merge_h_maint']} год.",
             "npm за 7 днів (зміна до попередніх 7):"]
    for pkg, (cur, before) in sorted(p["npm"].items(), key=lambda kv: -(kv[1][0] or 0)):
        if cur is not None:
            lines.append(f"  {pkg}: {cur:,} ({pct(cur, before)})".replace(",", " "))
    if p["releases"]:
        lines.append("Релізи: " + ", ".join(p["releases"][:8]) + (" …" if len(p["releases"]) > 8 else ""))
    lines.append("Найгарячіші обговорення: " + "; ".join(f"#{h['n']} ({h['comments']} комент.)" for h in p["hot"]))
    if prev:
        d = r["open_prs"] - prev["repo"]["open_prs"]
        lines.append(f"Черга PR за тиждень: {d:+d}.")
    return "\n".join(lines)


def latest(n=2):
    files = sorted(f for f in os.listdir(OUT) if f.endswith(".json")) if os.path.isdir(OUT) else []
    return [json.load(open(os.path.join(OUT, f), encoding="utf-8")) for f in files[-n:]]


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if "--text" not in sys.argv:
        p = collect()
        os.makedirs(OUT, exist_ok=True)
        json.dump(p, open(os.path.join(OUT, f"{p['date']}.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    hist = latest()
    print(text(hist[-1], hist[-2] if len(hist) > 1 else None))
