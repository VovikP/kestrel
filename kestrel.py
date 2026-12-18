"""Kestrel: watches x402-foundation/x402 for fresh TS/EVM bugs nobody has claimed yet.

Read-only on GitHub: never comments, never opens PRs. Reports to Telegram.
  python kestrel.py              # check, report new items, update state
  python kestrel.py --peek       # same, state untouched, nothing sent
  python kestrel.py --heartbeat  # also send "alive" when there is nothing new
Env: GH_TOKEN (for gh), TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.
State: state.json next to this file.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import learn

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state.json")
REPO = "x402-foundation/x402"
NAME = "🦅 Kestrel"
MAINTAINERS = {"phdargen", "mialbu", "CarsonRoscoe", "merl111", "lgalabru"}
ME = {"VovikP", "vladymyrozbatu"}
# Issues followed regardless of age: alert on maintainer replies, claims, PRs, closing.
FOLLOW = {4618: "zero payTo spend control", 4700: "namespace wildcard in facilitator"}

STACK = re.compile(r"typescript|@x402/|\.ts\b|\bnpm\b|\bfetch\b|axios|express|hono|next\.?js|fastify|"
                   r"\bmcp\b|evm|eip155|eip-?3009|permit2|\bbase\b|polygon|arbitrum|usdc|spendcontrols|"
                   r"facilitator|paymentmiddleware|webhook|settle", re.I)
BUGGY = re.compile(r"\[bug\]|\bbug\b|crash|throws|fails?\b|failing|broken|wrong|incorrect|regression|"
                   r"silently|drops?\b|ignores?\b|double[- ]pa|never ", re.I)
OTHER_CHAIN = re.compile(r"aptos|algorand|\bavm\b|canton|cardano|casper|concordium|hedera|keeta|\bnear\b|"
                         r"stellar|\bsui\b|solana|\bsvm\b|\btvm\b|\bton\b|xrpl|starknet|kaspa|mina|bitcoin|"
                         r"lightning|nano\b|python|\bgo\b sdk|java\b", re.I)
NOT_CODE = re.compile(r"proposal|\[spec|^spec:|extension proposal|showcase|show and tell|^show:|discussion|"
                      r"curation|sdk drift|roadmap|concept|third-party", re.I)
CLAIM = re.compile(r"pick (this|it) up|i'?ll take|i'?d like to (take|work|fix)|working on (this|a fix)|"
                   r"i have a (fix|change|patch|pr)|(change|fix|pr) (is )?ready|assign (it )?to me|"
                   r"opened #\d+|draft pr", re.I)
CODE_PATH = re.compile(r"(?:typescript/)?(?:packages|src)/[\w./-]+\.ts")


def gh(*args):
    out = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    if out.returncode:
        raise RuntimeError(out.stderr.strip()[:300])
    return json.loads(out.stdout) if out.stdout.strip() else None


ISSUE_Q = """query($n:Int!){repository(owner:"x402-foundation",name:"x402"){issue(number:$n){
 number title url state createdAt author{login} authorAssociation body labels(first:10){nodes{name}}
 assignees(first:3){nodes{login}}
 comments(last:30){totalCount nodes{author{login} createdAt body}}
 timelineItems(itemTypes:[CROSS_REFERENCED_EVENT,CONNECTED_EVENT],last:20){nodes{
  ... on CrossReferencedEvent{createdAt source{... on PullRequest{number url state author{login}}}}
  ... on ConnectedEvent{createdAt subject{... on PullRequest{number url state author{login}}}}}}}}}"""


def list_issues(since):
    """All issues (not PRs) updated since `since`, every page."""
    out = subprocess.run(["gh", "api", "-X", "GET", f"repos/{REPO}/issues", "-f", "state=open", "-f", f"since={since}",
                          "-f", "per_page=100", "--paginate", "--jq", ".[] | select(.pull_request | not)"],
                         capture_output=True, text=True, encoding="utf-8")
    if out.returncode:
        raise RuntimeError(out.stderr.strip()[:300])
    return sorted((json.loads(l) for l in out.stdout.splitlines() if l.strip()), key=lambda i: i["created_at"])


def issue_detail(n):
    return gh("api", "graphql", "-F", f"n={n}", "-f", f"query={ISSUE_Q}")["data"]["repository"]["issue"]


def claims(issue):
    """Open PRs, 'I'll take it' comments and assignees, ignoring the user's own."""
    prs = []
    for e in issue["timelineItems"]["nodes"]:
        pr = e.get("source") or e.get("subject") or {}
        if pr.get("state") == "OPEN" and "/x402-foundation/x402/" in pr.get("url", ""):
            prs.append(f"PR #{pr['number']} ({pr['author']['login']})")
    talk = [f"{c['author']['login']} {c['createdAt'][:10]}" for c in issue["comments"]["nodes"]
            if c["author"] and c["author"]["login"] not in ME and CLAIM.search(c["body"] or "")]
    assigned = [a["login"] for a in issue["assignees"]["nodes"] if a["login"] not in ME]
    return prs, talk, assigned


def score(issue):
    text = f"{issue['title']}\n{issue['body'] or ''}"
    labels = {l["name"] for l in issue["labels"]["nodes"]}
    if OTHER_CHAIN.search(issue["title"]) or NOT_CODE.search(issue["title"]):
        return 0
    s = 3 if "bug" in labels or BUGGY.search(issue["title"]) else (1 if BUGGY.search(text) else 0)
    s += 2 if STACK.search(issue["title"]) else (1 if STACK.search(text) else 0)
    s += 1 if CODE_PATH.search(text) else 0  # points at code = fixable
    s += 1 if {"typescript", "evm", "good first issue"} & labels else 0
    return s


_TREE = []


def code_check(body):
    """Which code paths named in the issue still exist on main (matched by path suffix)."""
    if not _TREE:
        _TREE.extend(gh("api", f"repos/{REPO}/git/trees/main?recursive=1", "--jq",
                        "[.tree[].path | select(startswith(\"typescript/\"))]"))
    found, missing = [], []
    for p in sorted(set(CODE_PATH.findall(body or "")))[:5]:
        hits = [t for t in _TREE if t == p or t.endswith("/" + p)]
        (found if hits else missing).append(hits[0] if len(hits) == 1 else p)
    return found, missing


def age(ts):
    mins = int((datetime.now(timezone.utc) - datetime.fromisoformat(ts.replace("Z", "+00:00"))).total_seconds() // 60)
    return f"{mins} хв" if mins < 120 else f"{mins // 60} год"


def candidate_report(issue, s):
    prs, talk, assigned = claims(issue)
    busy = prs + talk + assigned
    did = [f"прочитав issue і {issue['comments']['totalCount']} коментарів",
           "перевірив PR-посилання, заявки «беру» і призначення"]
    lines = [f"{'🔥 ВІЛЬНО' if not busy else '⏳ зайнято'} #{issue['number']} · оцінка {s} · {age(issue['createdAt'])} тому",
             issue["title"][:150], issue["url"]]
    if busy:
        lines.append("Хто взяв: " + ", ".join(busy))
    else:
        found, missing = code_check(issue["body"])
        if found or missing:
            did.append("звірив згадані файли з main")
        if found:
            lines.append("Файли є в main: " + ", ".join(found))
        if missing:
            lines.append("Файлів уже нема в main (можливо, виправлено/перенесено): " + ", ".join(missing))
        lines.append("Далі: відкрий сесію з Вектором — відтворення на твоєму ендпоінті, потім коментар і PR.")
    lines.append("Що зробив: " + "; ".join(did) + ".")
    lines.append("Кому написав: нікому (коментарі публікуєш ти).")
    return "\n".join(lines), not busy


def follow_report(n, label, issue, last):
    if issue["state"] != "OPEN":
        return f"✖ #{n} ({label}) закрито\n{issue['url']}"
    new = [c for c in issue["comments"]["nodes"] if c["author"] and c["createdAt"] > last]
    new_refs = [e for e in issue["timelineItems"]["nodes"] if e.get("createdAt", "") > last]
    if not (new or new_refs):
        return None
    prs, _, _ = claims(issue)
    who = ", ".join(("МЕЙНТЕЙНЕР " if c["author"]["login"] in MAINTAINERS else "") + c["author"]["login"] for c in new)
    return (f"👀 #{n} ({label}): нове від {who or 'посилання з PR'}; "
            f"{'відкриті ' + ', '.join(prs) if prs else 'PR ще нема'}\n{issue['url']}")


def send_telegram(text):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return "telegram: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set"
    for i in range(0, len(text), 3900):  # Telegram caps a message at 4096 chars
        data = urllib.parse.urlencode({"chat_id": chat, "text": text[i:i + 3900],
                                       "disable_web_page_preview": "true"}).encode()
        r = json.load(urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=30))
        if not r.get("ok"):
            return f"telegram: send failed ({r.get('description', '?')})"
    return None


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--peek", action="store_true")
    ap.add_argument("--heartbeat", action="store_true")
    ap.add_argument("--lessons", action="store_true", help="send the weekly 'what I learned' report and exit")
    ap.add_argument("--since", type=int, default=24, help="hours to look back on the first run")
    ap.add_argument("--min-score", type=int, default=None, help="override the learned threshold")
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    if a.lessons:
        text = learn.lessons()
        print(text)
        if not a.peek and (err := send_telegram(text)):
            sys.exit(err)
        return
    model = json.load(open(learn.MODEL, encoding="utf-8")) if os.path.exists(learn.MODEL) else {}
    min_score = a.min_score if a.min_score is not None else model.get("rules_min", 4)
    state = json.load(open(STATE, encoding="utf-8")) if os.path.exists(STATE) else {}
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    since = state.get("since") or (datetime.now(timezone.utc) - timedelta(hours=a.since)).strftime("%Y-%m-%dT%H:%M:%SZ")
    seen = set(state.get("seen", []))
    follow_seen = state.get("follow", {})
    stats = state.get("stats", {"checked": 0, "candidates": 0, "free": 0})

    fresh = list_issues(since)
    blocks, checked = [], 0
    for it in fresh:
        if "pull_request" in it or it["number"] in seen or it["created_at"] < since:
            continue
        seen.add(it["number"])
        checked += 1
        issue = issue_detail(it["number"])
        s = score(issue)
        p = learn.prob(model, learn.features(issue["title"], issue["body"] or "",
                                             [l["name"] for l in issue["labels"]["nodes"]],
                                             issue.get("authorAssociation", ""))) if model else None
        hit = (p >= model["thr"] and s > 0) if model.get("use_model") and a.min_score is None else s >= min_score
        if not hit:
            print(f"skip #{issue['number']} s={s} :: {issue['title'][:80]}")
            continue
        text, free = candidate_report(issue, s if p is None else f"{s}, шанс гонки {p:.0%}")
        stats["candidates"] += 1
        stats["free"] += free
        blocks.append(text)

    for n, label in FOLLOW.items():
        issue = issue_detail(n)
        text = follow_report(n, label, issue, follow_seen.get(str(n), now))
        if text:
            blocks.append(text)
        follow_seen[str(n)] = now
    stats["checked"] += checked

    if blocks:
        message = f"{NAME} · звіт\n\n" + "\n\n".join(blocks)
    elif a.heartbeat:
        message = (f"{NAME} · на посту. Нових кандидатів нема. Від запуску: перевірено {stats['checked']} issues, "
                   f"кандидатів {stats['candidates']}, вільних {stats['free']}. Нікому нічого не писав.")
    else:
        message = ""
    print(message or f"нічого нового (перевірено {checked})")
    if message and not a.peek:
        err = send_telegram(message)
        if err:
            print(err)
            sys.exit(1)
    if not a.peek:
        json.dump({"since": now, "seen": sorted(seen)[-2000:], "follow": follow_seen, "stats": stats},
                  open(STATE, "w", encoding="utf-8"), indent=1)


if __name__ == "__main__":
    main()
