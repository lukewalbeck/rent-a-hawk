#!/usr/bin/env python3
"""Watch RentSFNow (a large SF landlord) for units that match criteria.json.

RentSFNow lists ~100 SF units through the same JSON endpoint its search page
uses. Each run pulls every SF unit, drops wrong beds/price/neighborhood, then
opens the remaining unit pages (plain HTML) and judges them with cl_watch.evaluate,
so the rules match Craigslist exactly. New matches and near-misses are pushed to
ntfy. The first run seeds silently.
"""
import argparse
import html
import json
import os
import re
import sys

import history
import cl_watch as cw

BASE = "https://www.rentsfnow.com"
AJAX = BASE + "/wp-admin/admin-ajax.php"
C = cw.CRITERIA
MAX_PAGES = 20
MAX_PRICE = max(C["max_price"], C["cow_hollow"]["max_price"])  # evaluate() enforces the lower cap
# Every page's menu and footer mention "Parking", "Furnished" and "rent control".
# Only the text between these markers describes the unit.
UNIT_START, UNIT_END = "apply now", "get the best and latest from rentsfnow"

BEDS_RE = re.compile(r"(\d+)\s*Bed", re.I)
PRICE_RE = re.compile(r"\$\s?([\d,]{4,6})")
SQFT_RE = re.compile(r"(\d{3,4})\s*sqft", re.I)


def search_page(page):
    data = {
        "neighborhood": "", "city": "san-francisco", "price": f"1500,{MAX_PRICE}",
        "bedrooms": "", "bathrooms": "", "withdishwasher": "", "in_unit_laundry": "",
        "furnished": "", "pets_cats_only": "", "pets_dogs_only": "",
        "minprice": "1500", "maxprice": str(MAX_PRICE), "sort": "priority_value-desc",
        "view": "map", "comingsoon": "", "comingsoononly": "", "action": "wpas_ajax_load",
        "page": str(page), "latN": "37.86", "latS": "37.68", "lonE": "-122.35",
        "lonW": "-122.54", "type": "json",
    }
    r = cw.SESSION.post(AJAX, data=data, timeout=20,
                        headers={"Referer": BASE + "/apartments/sf/",
                                 "X-Requested-With": "XMLHttpRequest"})
    r.raise_for_status()
    return r.json()


def all_units():
    units, page = [], 1
    while page <= MAX_PAGES:
        j = search_page(page)
        batch = j.get("units") or []
        units += batch
        if not batch or page >= int(j.get("last_page") or 1):
            break
        page += 1
    return units


def summary(u):
    crit = html.unescape(u.get("criteria", ""))
    m = BEDS_RE.search(crit)
    beds = int(m.group(1)) if m else (0 if "studio" in crit.lower() else None)
    m = PRICE_RE.search(crit)
    price = int(m.group(1).replace(",", "")) if m else None
    return beds, price


def in_area(hood):
    h = (hood or "").lower()
    return any(n in h for n in C["neighborhoods"])


def unit_details(url):
    r = cw.get(url)
    if r is None or r.status_code != 200:
        return None
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(r.text, "html.parser")
    for t in soup(["script", "style"]):
        t.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" "))
    m = SQFT_RE.search(text)
    low = text.lower()
    start, end = low.find(UNIT_START), low.find(UNIT_END)
    unit = text[max(start, 0): end if end > start else len(text)]
    return {"text": unit, "sqft": int(m.group(1)) if m else None}


def facts(u, beds, price, page):
    """The unit in the shape cl_watch.evaluate expects."""
    low = page["text"].lower()
    low = low.replace("washer/dryer in apartment", "washer/dryer in unit")
    low = low.replace("washer/dryer in building", "laundry in building")
    return {"lat": None, "lon": None, "header": u["post_title"],
            "hood": (u.get("neightborhood") or "").lower(), "price": price, "sqft": page["sqft"],
            "beds": beds, "body": page["text"], "attrs": "apartment", "address": u["post_title"],
            "text": low, "furnished": "furnished" if u.get("is_furnished") else None,
            "trusted": True}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--recheck", action="store_true",
                    help="with --dry-run: judge every current unit, even ones already seen")
    cw.add_criteria_arg(ap)
    args = ap.parse_args()
    if args.dry_run:
        cw.start_dry_run()
    if args.recheck and not args.dry_run:
        ap.error("--recheck only works with --dry-run")
    topic = os.environ.get("NTFY_TOPIC", "").strip()

    state = cw.load_state()
    st = state.setdefault("rsfn", {"seen": {}, "fail_streak": 0, "alerted": False})
    first_run = not st["seen"]

    try:
        units = all_units()
    except Exception as e:  # noqa: BLE001
        st["fail_streak"] = st.get("fail_streak", 0) + 1
        print(f"RentSFNow search failed ({e}); streak {st['fail_streak']}.")
        if st["fail_streak"] >= 8 and not st.get("alerted"):
            cw.send(args, topic, "rent-a-hawk can't read RentSFNow",
                    "Their listings endpoint has failed for ~2 hours. Craigslist and the "
                    "email alerts are unaffected.", tags=["warning"], priority=3)
            st["alerted"] = True
        if not args.dry_run:
            cw.save_state(state)
        return cw.UNREADABLE if args.dry_run else None
    st["fail_streak"], st["alerted"] = 0, False
    print(f"{len(units)} RentSFNow SF units.")

    # Craigslist posts for these same units never give a size, so remember it here
    # for cl_watch: {url: [building, price, sqft]}.
    sizes = {k: v for k, v in st.get("unit_sizes", {}).items() if k in {BASE + u["url"] for u in units}}

    sent = 0
    for u in units:
        url = BASE + u["url"]
        beds, price = summary(u)
        key = f"{price}"
        judged = st["seen"].get(url) == key and not args.recheck
        if judged and url in sizes:
            continue
        st["seen"][url] = key          # new unit or a price change
        if first_run:
            continue
        if beds is None or beds not in C["beds"] or not price or price > MAX_PRICE:
            continue
        if not in_area(u.get("neightborhood")):
            continue
        d = unit_details(url)
        if d is None:
            if not judged:
                del st["seen"][url]    # retry next run
            continue
        sizes[url] = [cw.building_key(u["post_title"]), price, d["sqft"]]
        if judged:                     # only needed its size
            continue
        d = facts(u, beds, price, d)
        tier, reasons, flags = cw.evaluate({}, d)
        if tier == "reject":
            print(f"  - {u['post_title']}: {', '.join(reasons)}")
            continue
        if cw.is_repeat(state, tier, reasons, d, price):
            print(f"  = repeat of a place already sent: {u['post_title']}")
            continue
        size = f"{d['sqft']} sq ft" if d["sqft"] else "size unstated"
        msg = (f"${price:,} · {beds} bd · {size} · {u.get('neightborhood')}\n"
               + "".join(f"• {f}\n" for f in flags if f != "size unstated")
               + "RentSFNow (landlord's own site)")
        cw.emit("rentsfnow", tier, reasons, flags, u["post_title"], url, d)
        print(f"{cw.log_tag(tier, reasons)}: {u['post_title']} | ${price:,} | {url}")
        title, msg, tags, prio = cw.push_format(tier, reasons, u["post_title"], msg)
        cw.send(args, topic, title, msg, url, tags=tags, priority=prio)
        sent += 1

    by_building = {}
    for bldg, price, sqft in sizes.values():
        if bldg and sqft:
            by_building.setdefault(bldg, []).append([price, sqft])
    st["unit_sizes"], st["sizes"] = sizes, by_building
    if args.recheck:                   # hand the sizes to a cl_watch dry run
        cw.SIZES_FILE.write_text(json.dumps(by_building) + "\n")

    observed = []
    for u in units:
        beds, price = summary(u)
        url = BASE + u["url"]
        observed.append({"id": url, "address": u["post_title"], "price": price, "beds": beds,
                         "sqft": (sizes.get(url) or [None] * 3)[2], "hood": (u.get("neightborhood") or "").lower(), "url": url})
    history.record("rentsfnow", observed, complete=bool(units))

    if first_run:
        print("First run: seeded current units without notifying.")
    if not args.dry_run:
        cw.save_state(state)
    print(f"Done. {sent} RentSFNow listing(s) sent.")


if __name__ == "__main__":
    sys.exit(main())
