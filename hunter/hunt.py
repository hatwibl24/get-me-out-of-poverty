#!/usr/bin/env python3
"""Money hunter: looks for places where someone has already put up money.

  python3 hunter/hunt.py            look once
  python3 hunter/hunt.py --watch    keep looking until something fits, then stop
  python3 hunter/hunt.py --why      also show the near misses and why they failed

Edit rules.json to change what counts as a fit. It only reads public pages:
it never signs in, applies, pays or sends anything. Needs Python 3.9+, no installs.
"""
import argparse
import html
import json
import random
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SEEN = HERE / "seen.json"
FOUND = HERE / "found.md"
CASH_TOKENS = {"USD", "USDC", "USDT", "USDG"}


# ---------- helpers ----------
def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "money-hunter/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def get_json(url):
    return json.loads(get(url))


def plain(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def num(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def when(value):
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def has(text, words):
    """First listed word found as a whole word or phrase, else None."""
    for w in words:
        if re.search(r"(?<!\w)" + re.escape(w.lower()) + r"(?!\w)", text):
            return w
    return None


def lead(**kw):
    base = dict(source="", kind="", title="", url="", text="", pay=0.0, fee=0.0, entries=None,
                region="global", deadline=None, posted=None, problem=None, note="")
    base.update(kw)
    return base


# ---------- sources: each returns a list of leads ----------
def superteam_page(path):
    page = get("https://superteam.fun/earn/" + path)
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)

    def find(o):
        if isinstance(o, dict):
            if "description" in o and "slug" in o:
                return o
            o = list(o.values())
        if isinstance(o, list):
            for v in o:
                r = find(v)
                if r:
                    return r
        return None

    return (find(json.loads(m.group(1))) if m else None) or {}


def superteam_contests(rules):
    out = []
    items = get_json("https://superteam.fun/api/listings?context=all&tab=all&category=All"
                     "&status=open&sortBy=Date&order=asc")
    with ThreadPoolExecutor(4) as pool:
        pages = pool.map(lambda x: superteam_page(f"listing/{x['slug']}/"), items)
        for x, d in zip(items, pages):
            out.append(lead(
                source="Superteam", kind="contest", title=x["title"],
                url=f"https://superteam.fun/earn/listing/{x['slug']}/",
                text=plain(d.get("description")),
                pay=num(x.get("rewardAmount") or x.get("maxRewardAsk")),
                entries=(x.get("_count") or {}).get("Submission"),
                region=d.get("region") or "unknown", deadline=when(x.get("deadline")),
                problem=None if x.get("token") in CASH_TOKENS else f"pays in {x.get('token')}, not dollars"))
    return out


def superteam_grants(rules):
    d = get_json("https://superteam.fun/api/grants")
    items = d if isinstance(d, list) else d.get("grants", [])
    out = []
    with ThreadPoolExecutor(6) as pool:
        for g in pool.map(lambda x: superteam_page(f"grants/{x['slug']}/"), items):
            if not g:
                continue
            text = plain(g.get("description"))
            problem = None
            if g.get("isPaused") or not g.get("isActive", True):
                problem = "paused, not taking applications"
            elif "credits" in text[:400].lower():
                problem = "pays in credits, not cash"
            out.append(lead(source="Superteam", kind="grant", title=g["title"], text=text,
                            url=f"https://superteam.fun/earn/grants/{g['slug']}/",
                            pay=num(g.get("maxReward")), region=g.get("region") or "unknown", problem=problem))
    return out


def makefun(rules):
    out, cursor = [], None
    for _ in range(3):
        url = "https://make.fun/api/competitions?status=open&limit=100"
        d = get_json(url + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else ""))
        for x in d.get("items", []):
            out.append(lead(
                source="make.fun", kind="contest", title=x["title"], url="https://make.fun" + x["url"],
                text=plain(x.get("description")) + " " + " ".join(x.get("skills") or []),
                pay=num(x.get("potUsd") or x.get("rewardAmount")), fee=num(x.get("entryFeeUsd")),
                entries=x.get("submissionCount"), deadline=when(x.get("deadline")),
                note=f"{x.get('paidPlaces') or '?'} places paid"))
        cursor = d.get("next_cursor")
        if not cursor:
            break
    return out


def freelancer(rules):
    base = ("https://www.freelancer.com/api/projects/0.1/projects/active/?limit=50"
            "&sort_field=time_updated&full_description=true&query=")
    with ThreadPoolExecutor(4) as pool:
        pages = list(pool.map(lambda q: get_json(base + urllib.parse.quote(q)), rules["job_searches"]))
    out = {}
    for d in pages:
        for p in (d.get("result") or {}).get("projects") or []:
            b, cur = p.get("budget") or {}, p.get("currency") or {}
            pay = num(b.get("maximum") or b.get("minimum")) * num(cur.get("exchange_rate") or 1)
            hourly = p.get("type") == "hourly"
            out[p["id"]] = lead(
                source="Freelancer", kind="job", title=p.get("title", ""),
                url="https://www.freelancer.com/projects/" + str(p.get("seo_url", "")),
                text=plain(p.get("description") or p.get("preview_description")), pay=pay,
                entries=(p.get("bid_stats") or {}).get("bid_count"),
                posted=when(p.get("time_submitted") or p.get("submitdate")),
                problem="hourly job, total pay unknown" if hourly else None, note="top of their budget")
    return list(out.values())


def hacker_news(rules):
    """Remote contract work in the newest monthly "Who is hiring?" thread."""
    api = "https://hn.algolia.com/api/v1/search_by_date?"
    stories = get_json(api + "tags=story,author_whoishiring&hitsPerPage=20")["hits"]
    story = next((h for h in stories if "who is hiring" in (h.get("title") or "").lower()), None)
    if not story:
        raise ValueError("no hiring thread found")
    hits = get_json(api + f"tags=comment,story_{story['objectID']}&hitsPerPage=1000")["hits"]
    out = []
    for h in hits:
        text = plain(h.get("comment_text"))
        top_level = str(h.get("parent_id")) == story["objectID"]
        if top_level and has(text.lower(), ["remote"]) and has(text.lower(), ["contract", "contractor", "freelance"]):
            out.append(lead(source="Hacker News", kind="job", title=text[:90], text=text,
                            url="https://news.ycombinator.com/item?id=" + h["objectID"],
                            pay=None, posted=when(h.get("created_at")), note="pay may be in the post"))
    return out


SOURCES = [superteam_contests, superteam_grants, makefun, freelancer, hacker_news]


# ---------- judging ----------
def judge(x, rules, now=None):
    """Return a list of reasons the lead fails. Empty means it fits."""
    now = now or datetime.now(timezone.utc)
    text = (x["title"] + " " + x["text"]).lower()
    bad = []
    if x["problem"]:
        bad.append(x["problem"])
    if x["pay"] is not None and x["pay"] < rules["min_pay_usd"]:
        bad.append(f"pays only ${x['pay']:.0f}")
    if x["fee"] > rules["max_entry_fee_usd"]:
        bad.append(f"costs ${x['fee']:.2f} to enter")
    n = x["entries"]
    if n is not None and n > rules["max_entries_or_bids"]:
        bad.append(f"too crowded ({n})")
    if x["kind"] == "contest" and n is not None and x["pay"] / (n + 1) < rules["min_fair_share_usd"]:
        bad.append(f"bad odds (${x['pay'] / (n + 1):.0f} per entrant)")
    if x["region"].lower() not in {r.lower() for r in rules["my_regions"]}:
        bad.append(f"only for {x['region']}")
    if x["deadline"] and (x["deadline"] - now).total_seconds() < rules["min_hours_left"] * 3600:
        bad.append("closed or closing too soon")
    if x["posted"] and (now - x["posted"]).days > rules["max_job_age_days"]:
        bad.append("old post")
    if w := has(text, rules["scam_words"]):
        bad.append(f'scam sign: "{w}"')
    if w := has(text, rules["never_words"]):
        bad.append(f'on your never list: "{w}"')
    # Job descriptions mention everything, so for jobs only the title counts (Hacker News titles are post text).
    where = x["title"].lower() if x["source"] == "Freelancer" else text
    if rules["need_one_want_word"] and not has(where, rules["want_words"]):
        bad.append("not something you can build")
    return bad


# ---------- output ----------
def show(x):
    pay = "ask" if x["pay"] is None else f"${x['pay']:,.0f}"
    crowd = "unknown" if x["entries"] is None else x["entries"]
    end = f" | closes {x['deadline']:%d %b %H:%M} UTC" if x["deadline"] else ""
    note = f" ({x['note']})" if x["note"] else ""
    return f"{x['title']}\n  {x['source']} {x['kind']} | pay: {pay}{note} | competing: {crowd}{end}\n  {x['url']}"


def notify(count):
    print("\a", end="")
    if sys.platform == "darwin":
        msg = f'display notification "{count} lead(s) fit your rules" with title "Money hunter"'
        subprocess.run(["osascript", "-e", msg], check=False)


def look(show_why=False):
    rules = json.loads((HERE / "rules.json").read_text())
    seen = set(json.loads(SEEN.read_text())) if SEEN.exists() else set()
    leads, failed = [], []
    with ThreadPoolExecutor(len(SOURCES)) as pool:
        for src, job in [(s, pool.submit(s, rules)) for s in SOURCES]:
            try:
                leads += job.result()
            except Exception as e:  # one broken site must not stop the hunt
                failed.append(f"{src.__name__}: {e}")
    judged = [(x, judge(x, rules)) for x in leads]
    fits = [x for x, bad in judged if not bad and x["url"] not in seen]
    fits.sort(key=lambda x: (x["pay"] or 0) / ((x["entries"] or 0) + 1), reverse=True)

    print(f"[{datetime.now():%d %b %H:%M}] checked {len(leads)} leads, {len(fits)} new fit(s)")
    for f in failed:
        print("  could not check", f)
    if show_why:
        near = sorted((j for j in judged if len(j[1]) == 1), key=lambda j: -(j[0]["pay"] or 0))
        for x, bad in near[:15]:
            print(f"  near miss: {x['title'][:70]} -> {bad[0]}")
    if fits:
        body = "\n\n".join(show(x) for x in fits)
        print("\n" + body)
        with FOUND.open("a") as f:
            f.write(f"\n## Found {datetime.now():%Y-%m-%d %H:%M}\n\n{body}\n")
        SEEN.write_text(json.dumps(sorted(seen | {x["url"] for x in fits})))
    return fits, len(failed) == len(SOURCES)


def main():
    p = argparse.ArgumentParser(description="Hunt for paid work that fits rules.json")
    p.add_argument("--watch", action="store_true", help="keep looking until something fits")
    p.add_argument("--every", type=int, default=30, metavar="MIN", help="minutes between rounds (15 or more)")
    p.add_argument("--why", action="store_true", help="show near misses and why they failed")
    a = p.parse_args()
    while True:
        fits, all_failed = look(a.why)
        if fits:
            notify(len(fits))
            return 0
        if not a.watch:
            return 2 if all_failed else 1
        time.sleep(max(15, a.every) * 60 + random.randint(0, 60))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nStopped.")
