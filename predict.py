#!/usr/bin/env python3
"""
Rank apartments likely to come up for rent in the next 60 days (predictions.json).

THESE SCORES ARE PRIORITIES, NOT PREDICTIONS. They rest on three assumptions:
  * A "rented" date is inferred: it's the day a listing disappeared. Some of those
    were withdrawn or re-posted, not rented.
  * Every lease is assumed to run 12 months from that day.
  * Many tenants stay on, especially in San Francisco's rent-controlled buildings,
    where leaving means giving up a below-market rent. Month 12 is when a move is
    most likely, not when it is likely.
Use the list to decide which buildings to check or email first.

score = 100 x fit x (0.75 x lease age + 0.25 x building turnover)
  lease age  1.0 at 11-13 months since the unit last rented, falling off either side
  turnover   how many of the building's units came up in the last 24 months
  fit        1.0 would match criteria.json, 0.6 near-miss, 0.15 would be rejected

Usage:
  python predict.py                    # rebuild predictions.json, print a summary
  python predict.py --json             # print predictions.json (read-only)
  python predict.py --building "1515 Greenwich"   # one building's history, as JSON
  python predict.py --backfill         # look up past listing dates (slow, cached)
  python predict.py --update           # fold in the watchers' latest observations;
                                       # rebuilds predictions.json when it's a week old
  python predict.py --push             # also push Tier A buildings that score high
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

import cl_watch as cw   # shared: criteria, evaluate, ntfy
import history as H

PREDICTIONS_FILE = Path(__file__).with_name("predictions.json")
PUSHED_FILE = Path(__file__).with_name("pushed.json")
SCHEMA_VERSION = 1
HORIZON_DAYS = 60
REBUILD_DAYS = 7
MAX_PREDICTIONS = 40
PUSH_SCORE = 70
PUSH_AGAIN_DAYS = 30
BACKFILL_AGAIN_DAYS = 30
MONTH = 30.44
FIT = {"match": 1.0, "near": 0.6, "reject": 0.15}
NO_DATE_AGE = 0.10        # nothing dated: rank below anything with evidence
UNKNOWN_TURNOVER = 0.3
CAVEAT = ("Scores rank what to check first; they are not probabilities. Rented dates are inferred from "
          "listings disappearing, 12-month leases are assumed, and rent-controlled tenants often stay "
          "well past month 12.")
# Says who is asking, unlike a browser string: this only reads pages that allow it.
UA = "rent-a-hawk/1.0 (personal apartment search; reads a few pages a month)"


# ---------------- scoring ----------------
def lease_age_score(months):
    """0-1, peaking at 11-13 months."""
    if months < 9:
        return 0.05
    if months < 11:
        return 0.05 + 0.95 * (months - 9) / 2
    if months <= 13:
        return 1.0
    return max(0.1, 0.5 ** ((months - 13) / 6))


def lease_start(u):
    """(date, how) for the unit's current lease, or (None, None) if listed now or unknown."""
    if u["live_on"]:
        return None, None
    listed = u["listed_dates"][-1] if u["listed_dates"] else None
    removed = u["rented_or_removed_date"]
    if removed and (not listed or removed >= listed):
        return removed, "removed"
    return (listed, "listed") if listed else (None, None)


def turnover(units, unit_count, today):
    """Share of the building's units that came up in the last 24 months, or None."""
    since = (date.fromisoformat(today) - timedelta(days=730)).isoformat()
    n = sum(1 for u in units for d in u["listed_dates"] if d >= since)
    if not n:
        return None, 0
    # Without a known size, assume there are more units than the ones seen so far.
    return min(1.0, 2 * n / max(unit_count or 0, 4 * len(units), 1)), n


def fit(u, b):
    """Judge the unit with cl_watch.evaluate, using what is known about the building."""
    b = b or {}
    laundry = u.get("laundry") or b.get("laundry")
    words = ["apartment building"]
    words += {"in-unit": ["laundry in unit"], "shared": ["shared laundry"]}.get(laundry, [])
    if b.get("parking"):
        words.append("garage parking")
    if b.get("rent_controlled"):
        words.append("rent control")
    if b.get("built"):
        words.append(f"built in {b['built']}")
    text = ". ".join(words)
    addr = b.get("address") or u["address"]
    price = u["rent_history"][-1][1] if u["rent_history"] else u.get("seed_price")
    tier, reasons, _ = cw.evaluate({}, {
        "lat": None, "lon": None, "header": "", "hood": (b.get("hood") or u.get("hood") or "").lower(),
        "price": price, "sqft": u["sqft"], "beds": 2 if u["beds"] is None else u["beds"], "body": text, "attrs": "apartment",
        "address": addr, "text": text, "trusted": True})
    if u["beds"] is None and tier != "reject":     # judged as a 2BR above
        tier, reasons = "near", reasons + ["bedroom count unknown"]
    return tier, reasons


def next_window(start, today):
    """The next stretch 11-13 months after a yearly anniversary of the lease."""
    s, t = date.fromisoformat(start), date.fromisoformat(today)
    k = 1
    while s + timedelta(days=(12 * k + 1) * MONTH) < t:
        k += 1
    return [(s + timedelta(days=(12 * k + d) * MONTH)).isoformat() for d in (-1, 1)]


def action(b, evidence_date, tier):
    if not b:
        return "Watch for a new listing"
    see = f"Check the manager's page: {b['manager_url']}" if b.get("manager_url") else "Look up the manager's page"
    if tier == "reject":
        return see + " (low priority: the last known unit doesn't fit your criteria)"
    if evidence_date:
        return see + ", and email to ask what's coming up"
    return see + ", and email to ask about upcoming vacancies"


def score_unit(u, b, siblings, today):
    start, how = lease_start(u)
    months = H.days_between(start, today) / MONTH if start else None
    age = lease_age_score(months) if start else NO_DATE_AGE
    rate, n = turnover(siblings, (b or {}).get("units"), today)
    tier, reasons = fit(u, b)
    score = 100 * FIT[tier] * (0.75 * age + 0.25 * (UNKNOWN_TURNOVER if rate is None else rate))
    approx = start in u.get("approx_dates", [])
    if not start:
        confidence = "none"
    elif how == "listed" or approx:
        confidence = "low"
    else:
        confidence = "medium"
    notes = []
    if not start:
        notes.append("No dated listing found")
    elif how == "removed":
        notes.append(f"Listing disappeared {start}; assumed rented then")
    else:
        notes.append(f"Listed {start}{' (approximate)' if approx else ''}; no end date seen, assumed rented soon after")
    if not u["unit"] and start:
        notes.append("The listing didn't name a unit")
    if u.get("city_unverified"):
        notes.append("City not confirmed")
    return {
        "address": (b or {}).get("address") or u["address"].title(), "unit": u["unit"].upper() or None,
        "building": (b or {}).get("name"), "tier": (b or {}).get("tier"),
        "score": round(score, 1), "confidence": confidence,
        "beds": u["beds"], "sqft": u["sqft"],
        "last_rent": u["rent_history"][-1][1] if u["rent_history"] else u.get("seed_price"),
        "months_since_last_rented": round(months, 1) if start else None,
        "next_window": next_window(start, today) if start else None,
        "fit": tier, "fit_reasons": reasons,
        "evidence": {"last_date": start, "last_date_type": how, "listings_last_24_months": n,
                     "sources": u["source_urls"][-3:], "notes": notes},
        "suggested_action": action(b, start, tier),
    }


def buildings_index(w):
    return {k: b for tier in ("tier_a", "tier_b") for b in w[tier] for k in b["keys"]}


def in_target_area(u):
    return any(n in (u.get("hood") or "").lower() for n in cw.NEIGHBORHOODS + cw.SAUS["names"])


def build(h, w, today):
    idx = buildings_index(w)
    groups = {}
    for u in h["units"].values():
        b = idx.get(u["address"])
        groups.setdefault(b["key"] if b else u["address"], []).append(u)

    ranked, listed_now, drops = [], [], []
    for b in w["tier_a"] + w["tier_b"]:
        groups.setdefault(b["key"], [])
    for key, units in groups.items():
        b = idx.get(key)
        for u in units:
            rents = u["rent_history"]
            if b and len(rents) > 1 and rents[-1][1] < rents[-2][1] and H.days_between(rents[-1][0], today) <= 30:
                drops.append({"address": b["address"], "unit": u["unit"].upper() or None, "building": b["name"],
                              "tier": b["tier"], "old_rent": rents[-2][1], "new_rent": rents[-1][1],
                              "date": rents[-1][0], "sources": u["source_urls"][-3:]})
        if b and b["tier"] == "B":
            continue                          # price drops only
        if not b:
            units = [u for u in units if in_target_area(u) and not u.get("city_unverified")]
        rows = []
        for u in units:
            # Researched listings never report "gone", so count recent ones as still up.
            recent = u["listed_dates"] and not (u["rented_or_removed_date"] or "") >= u["listed_dates"][-1] \
                and H.days_between(u["listed_dates"][-1], today) <= H.SAME_LISTING_DAYS
            if u["live_on"] or recent:
                if b:
                    tier, reasons = fit(u, b)
                    listed_now.append({"address": b["address"], "unit": u["unit"].upper() or None,
                                       "building": b["name"], "tier": b["tier"], "beds": u["beds"],
                                       "rent": u["rent_history"][-1][1] if u["rent_history"] else None,
                                       "listed": u["listed_dates"][-1] if u["listed_dates"] else None,
                                       "confirmed_live": bool(u["live_on"]), "fit": tier, "fit_reasons": reasons,
                                       "sources": u["source_urls"][-3:]})
                continue
            if lease_start(u)[0]:
                rows.append(score_unit(u, b, units, today))
        if b and not rows:                    # keep every Tier A building on the list
            blank = H.new_unit(b["key"], "")
            rows.append(score_unit(blank, b, units or [blank], today))
        ranked += rows
    ranked.sort(key=lambda r: (-r["score"], r["address"], r["unit"] or ""))
    tier_a = [r for r in ranked if r["tier"] == "A"]
    others = [r for r in ranked if r["tier"] != "A" and r["score"] >= 5][:max(0, MAX_PREDICTIONS - len(tier_a))]
    out = sorted(tier_a + others, key=lambda r: (-r["score"], r["address"], r["unit"] or ""))
    for i, r in enumerate(out, 1):
        r["rank"] = i
    return {"schema_version": SCHEMA_VERSION, "generated_at": cw.now_iso(), "horizon_days": HORIZON_DAYS,
            "caveat": CAVEAT, "predictions": out, "listed_now": listed_now, "price_drops": drops}


def save_predictions(p):
    PREDICTIONS_FILE.write_text(json.dumps(p, indent=1, ensure_ascii=False) + "\n")


def load_predictions():
    try:
        return json.loads(PREDICTIONS_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def summary(p):
    lines = [f"Upcoming-listing priorities, {p['generated_at'][:10]} (next {p['horizon_days']} days)", p["caveat"], ""]
    for r in p["predictions"][:15]:
        unit = f" #{r['unit']}" if r["unit"] else ""
        rent = f"${r['last_rent']:,}" if r["last_rent"] else "rent ?"
        age = f"{r['months_since_last_rented']} mo since last listing" if r["months_since_last_rented"] is not None else "no dates"
        lines.append(f"{r['rank']:>2}. {r['score']:>5}  {r['address']}{unit}  {rent}  {age}  "
                     f"[{r['confidence']} confidence, {r['fit']}{': ' + '; '.join(r['fit_reasons']) if r['fit_reasons'] else ''}]")
    for title, key in (("Listed now", "listed_now"), ("Price drops", "price_drops")):
        if p[key]:
            lines += ["", f"{title}:"]
        for r in p[key]:
            unit = f" #{r['unit']}" if r["unit"] else ""
            what = f"${r['old_rent']:,} -> ${r['new_rent']:,}" if key == "price_drops" else \
                f"{'$' + format(r['rent'], ',') if r['rent'] else 'rent ?'} since {r['listed']} ({r['fit']})"
            lines.append(f"  {r['address']}{unit}  {what}")
    return "\n".join(lines)


# ---------------- history upkeep ----------------
def ensure_seeded(h, w):
    """First run: import seen.json (read-only) and the dated events in watchlist.json."""
    if not h.get("seeded_from_seen"):
        H.seed_from_seen(h, cw.load_state())
    if h.get("watchlist_events") != w["researched"]:
        for b in w["tier_a"]:
            for g in b.get("events", []):
                for ev in g["events"]:
                    H.add_event(h, b["key"], g["unit"], g["beds"], ev, "research")
                if g.get("laundry"):
                    h["units"][H.unit_key(b["key"], g["unit"], g["beds"])]["laundry"] = g["laundry"]
        h["watchlist_events"] = w["researched"]


EVENT = r"(Listed for Rent|Rental Removed|Price Changed)"
DATE = r"([A-Z][a-z]{2} \d{1,2}, \d{4})"
PAGE_EVENT_RE = re.compile(DATE + r"\s+(?:Date\s+)?" + EVENT + r"[^$A-Z]{0,20}(?:\$([\d,]{4,7}))?")
KIND = {"Listed for Rent": "listed", "Rental Removed": "removed", "Price Changed": "price"}


def page_events(html, url):
    text = re.sub(r"\s+", " ", BeautifulSoup(html, "html.parser").get_text(" "))
    return [{"date": datetime.strptime(d, "%b %d, %Y").date().isoformat(), "event": KIND[k],
             "price": int(p.replace(",", "")) if p else None, "url": url}
            for d, k, p in dict.fromkeys(PAGE_EVENT_RE.findall(text))]


def robots_allow(url, cache={}):
    p = urlsplit(url)
    if p.netloc not in cache:
        rp = RobotFileParser()
        try:
            r = requests.get(f"{p.scheme}://{p.netloc}/robots.txt", headers={"User-Agent": UA}, timeout=20)
            # No robots.txt (404) means no rules; any other failure is treated as a no.
            rp.parse(r.text.splitlines() if r.status_code == 200 else
                     [] if r.status_code == 404 else ["User-agent: *", "Disallow: /"])
        except requests.RequestException:
            rp.parse(["User-agent: *", "Disallow: /"])
        cache[p.netloc] = rp
    return cache[p.netloc].can_fetch(UA, url)


def backfill(h, w):
    """Look for dated rental history on public pages. One polite request per page, at
    most every 30 days. A page that refuses is recorded and left alone, never retried
    another way."""
    day = H.today()
    for b in w["tier_a"]:
        for url in b.get("backfill_urls", []):
            old = h["backfill"].get(url)
            if old and H.days_between(old["checked"], day) < BACKFILL_AGAIN_DAYS:
                print(f"  cached ({old['status']}): {url}")
                continue
            events, status = [], "blocked by robots.txt"
            if robots_allow(url):
                try:
                    r = requests.get(url, headers={"User-Agent": UA}, timeout=30)
                    status = "ok" if r.status_code == 200 else f"HTTP {r.status_code}"
                    events = page_events(r.text, url) if r.status_code == 200 else []
                except requests.RequestException as e:
                    status = f"failed: {type(e).__name__}"
                time.sleep(5)
            if status == "ok" and not events:
                status = "ok, no dated rental history on the page"
            m = H.parse_url(url)
            unit = m[1] if m else ""
            known = next((g for g in b["events"] if (g["unit"] or "") == (unit or "")), None)
            for ev in events:
                H.add_event(h, b["key"], unit, known["beds"] if known else None, ev, "backfill")
            h["backfill"][url] = {"checked": day, "status": status, "events": len(events)}
            print(f"  {status}, {len(events)} event(s): {url}")


def push_high_scores(args, p):
    """At most one push per Tier A building every 30 days (tracked in pushed.json)."""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    try:
        pushed = json.loads(PUSHED_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        pushed = {}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=PUSH_AGAIN_DAYS)).isoformat()
    for r in p["predictions"]:
        key = f"predict:{r['address'].lower()}"
        if r["tier"] != "A" or r["score"] < PUSH_SCORE or pushed.get(key, "") > cutoff:
            continue
        rent = f" · last ${r['last_rent']:,}" if r["last_rent"] else ""
        cw.send(args, topic, f"May open up soon: {r['building']}",
                f"{r['address']}{' #' + r['unit'] if r['unit'] else ''}{rent} · score {r['score']}\n"
                f"{r['evidence']['notes'][0]} ({r['months_since_last_rented']} months ago).\n"
                f"A guess from lease timing, not a listing. {r['suggested_action']}",
                url=(r["evidence"]["sources"] or [None])[-1], tags=["crystal_ball"], priority=3, label="Open source")
        if topic and not args.dry_run:
            pushed[key] = cw.now_iso()
            PUSHED_FILE.write_text(json.dumps(pushed, indent=1, sort_keys=True) + "\n")


# ---------------- commands ----------------
def show_building(h, w, name, today):
    want = H.parse_address(name)
    b = next((b for t in ("tier_a", "tier_b") for b in w[t]
              if (want and want[0] in b["keys"]) or name.lower() in b["name"].lower()), None)
    keys = b["keys"] if b else {want[0]} if want else set()
    units = [u for u in h["units"].values() if u["address"] in keys]
    if not b and not units:
        return None
    rows = [score_unit(u, b, units, today) for u in units if lease_start(u)[0]]
    return {"schema_version": SCHEMA_VERSION, "caveat": CAVEAT,
            "building": {k: v for k, v in (b or {"address": name}).items() if k not in ("keys", "key", "events")},
            "score": max((r["score"] for r in rows), default=None),
            "predictions": sorted(rows, key=lambda r: -r["score"]), "history": units}


def main():
    ap = argparse.ArgumentParser(description="Rank apartments likely to come up for rent soon.")
    ap.add_argument("--json", action="store_true", help="print predictions.json; changes nothing")
    ap.add_argument("--building", metavar="ADDRESS", help="print one building's history and scores as JSON")
    ap.add_argument("--backfill", action="store_true", help="look up past listing dates (slow, cached)")
    ap.add_argument("--update", action="store_true", help="fold in the watchers' latest observations")
    ap.add_argument("--push", action="store_true", help="push Tier A buildings that score high")
    ap.add_argument("--dry-run", action="store_true", help="write and push nothing")
    cw.add_criteria_arg(ap)
    args = ap.parse_args()

    today = H.today()
    h, w = H.load(), H.load_watchlist()
    if args.json or args.building:            # read-only
        ensure_seeded(h, w)
        # Trying out other criteria needs a fresh ranking; the saved one used the real file.
        out = show_building(h, w, args.building, today) if args.building else \
            (None if cw.CUSTOM_CRITERIA else load_predictions()) or build(h, w, today)
        if out is None:
            print(json.dumps({"error": f"no history for {args.building!r}"}))
            return 1
        print(json.dumps(out, indent=1, ensure_ascii=False))
        return 0

    ensure_seeded(h, w)
    try:
        obs = json.loads(H.OBS_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        obs = {}
    if obs:
        print(f"{H.fold(h, obs)} unit(s) newly listed or gone, from {', '.join(sorted(obs))}.")
    if args.backfill:
        backfill(h, w)
    if not args.dry_run:
        H.save(h)
        H.OBS_FILE.unlink(missing_ok=True)

    last = load_predictions()
    if args.update and last and H.days_between(last["generated_at"], today) < REBUILD_DAYS:
        print(f"History updated ({len(h['units'])} units). Predictions are from {last['generated_at'][:10]}; rebuilt weekly.")
        return 0
    p = build(h, w, today)
    if not args.dry_run:
        save_predictions(p)
    print(summary(p))
    if args.push:
        push_high_scores(args, p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
