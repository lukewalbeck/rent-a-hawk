#!/usr/bin/env python3
"""
Craigslist SF apartment watcher -> free push notifications via ntfy.sh

Every run:
  1. Loads your filtered Craigslist search (newest first).
  2. Skips posts it has already seen (seen.json).
  3. Opens each NEW post and checks it against criteria.json (neighborhood,
     sq ft, in-unit laundry, real parking, unfurnished; rent control preferred/labelled).
  4. Pushes matches to your phone, with flags for things to ask about, and
     near-misses labelled with what's missing.

Usage:
  python cl_watch.py                 # normal run (used by GitHub Actions)
  python cl_watch.py --dry-run       # print matches, don't notify or save
  python cl_watch.py --test-notify   # send one test push to check your phone
  python cl_watch.py --notify-existing  # first run: alert on current listings too
  python cl_watch.py --dry-run --recheck  # re-judge every current post, seen or not
"""
import argparse
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urljoin

import requests
from bs4 import BeautifulSoup

import history  # per-unit listing history, for predict.py

# ============================================================
# YOUR SEARCH — edit these
# ============================================================
SEARCH_BASE = "https://sfbay.craigslist.org/search/sfc/apa"
MARIN_BASE = "https://sfbay.craigslist.org/search/nby/apa"
# What counts as a match lives in criteria.json (shared with email_watch.py and
# Claude's hourly check). Edit that file, not these lines.
DEFAULT_CRITERIA = Path(__file__).with_name("criteria.json")


def criteria_path():
    """--criteria is read here, before argparse, because the settings below (and in
    every script that imports this one) are built from the file at import time."""
    for i, a in enumerate(sys.argv):
        if a.startswith("--criteria="):
            return Path(a.split("=", 1)[1])
        if a == "--criteria" and i + 1 < len(sys.argv):
            return Path(sys.argv[i + 1])
    return DEFAULT_CRITERIA


def add_criteria_arg(ap):
    ap.add_argument("--criteria", default="criteria.json", metavar="FILE",
                    help="use another criteria file, to try out changes (default: criteria.json)")


CRITERIA_FILE = criteria_path()
CUSTOM_CRITERIA = CRITERIA_FILE.resolve() != DEFAULT_CRITERIA.resolve()
try:
    CRITERIA = json.loads(CRITERIA_FILE.read_text())
except (OSError, json.JSONDecodeError) as e:
    sys.exit(f"Can't read criteria file {CRITERIA_FILE}: {e}")
COW = CRITERIA["cow_hollow"]
SAUS = CRITERIA["sausalito"]
SEARCH_PARAMS = [
    ("min_bedrooms", str(min(CRITERIA["beds"]))),
    ("max_bedrooms", str(max(CRITERIA["beds"]))),
    # Cow Hollow near-misses may cost more than max_price; evaluate() enforces both.
    ("max_price", str(max(CRITERIA["max_price"], COW["max_price"]))),
    # No laundry/parking checkboxes: many landlords don't tick them. Each post's
    # text is checked instead.
    ("sort", "date"),        # newest first
]
MARIN_PARAMS = [
    ("query", "|".join(SAUS["names"][:1] + [f'"{n}"' for n in SAUS["names"][1:]])),
    ("min_bedrooms", str(SAUS["min_beds"])),
    ("max_bedrooms", str(max(CRITERIA["beds"]))),
    ("max_price", str(SAUS["max_price"])),
    ("sort", "date"),
]
MAX_PRICE = CRITERIA["max_price"]
TARGET_PRICE = CRITERIA["target_price"]   # flag anything above this
MIN_SQFT = CRITERIA["min_sqft"]           # reject if listed smaller; flag if not listed
NEIGHBORHOODS = CRITERIA["neighborhoods"]  # matched against label, title, opening text
AREA_BOXES = [tuple(b) for b in CRITERIA["area_boxes"]]  # (lat_min, lat_max, lon_min, lon_max)
REJECT_PHRASES = [p.lower() for p in CRITERIA.get("reject_phrases", [])]
EXCLUDE_HOODS = [h.lower() for h in CRITERIA.get("exclude_neighborhoods", [])]
AMBIGUOUS_LABELS = [h.lower() for h in CRITERIA.get("ambiguous_labels", [])]
GENERIC_HOODS = {"", "san francisco", "sf", "city of san francisco", "san francisco, ca"}

ALERT_AFTER_FAILURES = 4    # consecutive blocked runs (~1 hour) before alerting
MAX_DETAIL_FETCHES = 25      # per run, to stay polite; leftovers go next run
STATE_FILE = Path(__file__).with_name("seen.json")
SIZES_FILE = Path(__file__).with_name(".rsfn_sizes.json")   # dry runs only; not committed
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
# ============================================================

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})

IN_UNIT = ["w/d in unit", "washer/dryer in unit", "washer & dryer in unit",
           "washer and dryer in unit", "in-unit laundry", "in unit laundry",
           "laundry in unit", "in-unit washer", "in unit washer",
           "washer/dryer in the unit", "in-unit w/d", "in unit w/d", "w+d in unit",
           "in-home washer", "in home washer"]
SHARED_LAUNDRY = ["laundry on site", "laundry on-site", "on-site laundry", "onsite laundry", "laundry onsite",
                  "laundry in bldg", "laundry in building", "shared laundry",
                  "coin laundry", "coin-op", "coin op", "laundry room"]
REAL_PARKING = ["attached garage", "detached garage", "off-street parking", "garage parking",
                "parking included", "1 car parking", "one-car parking", "one car parking",
                "parking space", "parking spot", "carport", "garage"]
DELETED = ["this posting has been deleted", "this posting has expired",
           "this posting has been flagged for removal", "posting not found"]
SCAM_PHRASES = ["wire transfer", "western union", "moneygram", "zelle", "cashapp", "cash app",
                "out of the country", "out of town", "out of state", "missionary",
                "deposit to hold", "deposit before", "before viewing", "before the viewing",
                "keys will be mailed", "keys mailed", "god bless", "airbnb will handle",
                "text me your phone", "text me your number", "your phone number", "text me at",
                "holding fee", "hold fee", "whatsapp", "google voice", "reply with your email",
                "send me your", "gift card", "crypto", "bitcoin"]
# Rent below these is effectively never real in these neighborhoods.
SCAM_PRICE_FLOOR = {int(k): v for k, v in CRITERIA["scam_price_floor"].items()}  # reject below
BELOW_MARKET = {int(k): v for k, v in CRITERIA["below_market_flag"].items()}    # flag "verify"
ADDRESS_RE = re.compile(
    r"\b\d{2,5}[A-Za-z]?\s+(?:[A-Z][a-z]+\s){0,3}(?:St|Street|Ave|Avenue|Blvd|Boulevard|"
    r"Way|Ter|Terrace|Pl|Place|Ct|Court|Dr|Drive|Ln|Lane|Rd|Road)\b")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get(url, tries=2):
    for attempt in range(tries):
        try:
            r = SESSION.get(url, timeout=20)
            return r
        except requests.RequestException as e:
            if attempt == tries - 1:
                print(f"  ! request failed: {url}: {e}", file=sys.stderr)
            time.sleep(3)
    return None


def parse_price(text):
    m = re.search(r"\$\s?([\d,]{3,7})", text or "")
    return int(m.group(1).replace(",", "")) if m else None


def listing_key(url):
    last = url.split("?")[0].rstrip("/").split("/")[-1]
    return last[:-5] if last.endswith(".html") else last


# ---------------- search page ----------------
def parse_search(html, base_url):
    soup = BeautifulSoup(html, "html.parser")
    items, seen_urls = [], set()

    for li in soup.select("li.cl-static-search-result"):
        a = li.find("a", href=True)
        if not a:
            continue
        url = urljoin(base_url, a["href"])
        if url in seen_urls:
            continue
        seen_urls.add(url)
        price_el = li.select_one(".price")
        loc_el = li.select_one(".location")
        title = li.get("title") or (li.select_one(".title") or a).get_text(" ", strip=True)
        items.append({
            "url": url,
            "title": title.strip(),
            "price": parse_price(price_el.get_text() if price_el else ""),
            "hood": loc_el.get_text(" ", strip=True).lower() if loc_el else "",
        })

    if not items:  # fallback if Craigslist changes its markup
        for a in soup.find_all("a", href=True):
            h = a["href"]
            if "/view/d/" in h or re.search(r"/apa/d/.+\.html", h):
                url = urljoin(base_url, h)
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                text = a.get_text(" ", strip=True)
                items.append({"url": url, "title": text, "price": parse_price(text), "hood": ""})
    return items


# ---------------- listing page ----------------
def check_listing(url):
    """Return dict with details + verdict, or None if it couldn't be fetched."""
    r = get(url)
    if r is None or r.status_code >= 500:
        return None
    if r.status_code == 404:
        return {"gone": True}
    soup = BeautifulSoup(r.text, "html.parser")
    # Drop Craigslist's own boilerplate ("DO NOT wire funds (e.g. Western Union)",
    # safety notices, reply tips) so it isn't mistaken for the poster's words.
    for junk in soup.select(".avoid-scams, aside.tsb, .notices, .reply-info, "
                            "script, style, noscript"):
        junk.decompose()
    full = soup.get_text(" ", strip=True)
    low = full.lower()
    if any(p in low for p in DELETED):
        return {"gone": True}

    header_el = soup.select_one("h1") or soup.select_one(".postingtitle")
    header = header_el.get_text(" ", strip=True) if header_el else ""
    page_title = soup.title.get_text(strip=True) if soup.title else ""
    body_el = soup.select_one("#postingbody") or soup.select_one(".body")
    body = body_el.get_text(" ", strip=True) if body_el else ""
    body = body.replace("QR Code Link to This Post", "").strip()
    attrs = " ".join(e.get_text(" ", strip=True)
                     for e in soup.select(".attrgroup, .mapAndAttrs, .attr, .attrs"))
    addr_el = soup.select_one(".mapaddress") or soup.select_one(".address")
    address = addr_el.get_text(" ", strip=True) if addr_el else ""

    hood = ""
    m = re.search(r"\(([^()]{3,60})\)\s*$", header) or re.search(r"\(([^()]{3,60})\)", header)
    if m:
        hood = m.group(1).strip().lower()

    sqft = None
    m = re.search(r"(\d{3,5})\s*(?:ft2|ft²|sq\.?\s?ft|sqft|square\s+feet)", (header + " " + attrs + " " + body).lower())
    if m:
        sqft = int(m.group(1))

    beds = None
    m = re.search(r"(\d)\s*(?:br|bd|bed)", (header + " " + attrs).lower())
    if m:
        beds = int(m.group(1))

    lat = lon = None
    geo = soup.select_one("[data-latitude][data-longitude]")
    if geo:
        try:
            lat, lon = float(geo["data-latitude"]), float(geo["data-longitude"])
        except ValueError:
            pass
    if lat is None:
        m = re.search(r'"latitude"\s*:\s*(-?\d+\.\d+).{0,80}?"longitude"\s*:\s*(-?\d+\.\d+)', r.text, re.S)
        if m:
            lat, lon = float(m.group(1)), float(m.group(2))

    return {
        "gone": False,
        "lat": lat, "lon": lon,
        "header": header or page_title,
        "hood": hood,
        "price": parse_price(header) or parse_price(page_title),
        "sqft": sqft,
        "beds": beds,
        "body": body,
        "attrs": attrs.lower(),
        "address": address,
        "text": low,
    }


DATE_CTX_RE = re.compile(
    r"(open house|showing|available|move[- ]in)[^.\n]{0,40}?\b(\d{1,2})/(\d{1,2})\b")


def stale_dates(text, today=None):
    """True if an open-house / availability date in the post can't be current."""
    today = today or datetime.now().date()
    for m in DATE_CTX_RE.finditer(text):
        kind, mo, day = m.group(1), int(m.group(2)), int(m.group(3))
        if not (1 <= mo <= 12 and 1 <= day <= 31):
            continue
        deltas = []
        for yr in (today.year - 1, today.year, today.year + 1):
            try:
                deltas.append((today.replace(year=yr, month=mo, day=day) - today).days)
            except ValueError:
                pass
        if not deltas:
            continue
        # Open houses happen within weeks; move-in dates can be months out.
        lo, hi = (-14, 45) if kind in ("open house", "showing") else (-60, 200)
        if not any(lo <= dl <= hi for dl in deltas):
            return True
    return False


# ---------------- rules shared by every watcher ----------------
RC_NO_RE = re.compile(
    r"(?:not|isn't|no|non|without|exempt from|not covered by|not under)[\s-]+(?:\w+\s+){0,4}?rent[\s-]*(?:control|ordinance|stabiliz)"
    r"|rent[\s-]*control(?:led)?\s*:\s*no\b|exempt from [^.]{0,40}rent (?:control|ordinance)")
RC_YES_RE = re.compile(r"rent[\s-]*control|rent ordinance|rent[\s-]*stabiliz")
YEAR_RE = re.compile(r"(?:built in|year built:?|built:?|constructed in|circa)\s*(1[89]\d\d|20\d\d)\b")
MULTI_RE = re.compile(r"\b(?:[2-9]|[1-9]\d{1,2})[\s-]*units?\b|\bapartment (?:building|community|complex)\b|\bapartment\b"
                      r"|\bflat\b|\bduplex\b|\btriplex\b|\bfourplex\b")
# "condo quality" / "condo-style" describes finishes, not ownership.
CONDO_SFH_RE = re.compile(r"\bcondo(?:minium)?s?\b(?![\s-]*(?:quality|like|style|grade|finish|level|conver))"
                          r"|\bsingle[\s-]family\b|\btownho(?:me|use)\b")


def rent_control(text, attrs=""):
    """'yes', 'no' or 'unconfirmed'. Yes = the listing says so, or a multi-unit
    building from before mid-1979 that isn't a condo or single-family home."""
    if RC_NO_RE.search(text):
        return "no"
    if RC_YES_RE.search(text):
        return "yes"
    m = YEAR_RE.search(text)
    if m:
        year = int(m.group(1))
        if year >= 1980:
            return "no"
        if year < 1979 and MULTI_RE.search(attrs + " " + text) and not CONDO_SFH_RE.search(attrs + " " + text):
            return "yes"
    return "unconfirmed"


FURNISHED_RE = re.compile(
    r"(?<!un)(?<!un-)(?<!not )(?<!virtually )\bfurnished\b"
    r"(?!\s+(?:appliances?|kitchens?|lobby|roof|rooftop|patio|deck|courtyard|garden|common|lounge|model|with a (?:fridge|refrigerator)))")
UNFURNISHED_RE = re.compile(r"\bun-?furnished\b|\bnot furnished\b")
SHORT_TERM_RE = re.compile(r"(?<!no )(?<!not )\b(?:corporate (?:housing|rental|lease)|short[\s-]*term (?:rental|lease|stay|housing|furnished)s?"
                           r"|vacation rental)\b(?!\s*(?:not|are not|is not|prohibited))")


# "garage parking not available, street parking only" is a no, not a yes.
NO_PARKING_RE = re.compile(
    r"(?:(?:garage|off-street|on-site|onsite)\s+)?(?:parking|garage)(?:\s+(?:space|spot)s?)?\s+(?:is\s+|are\s+)?"
    r"(?:not (?:available|included|provided|offered)|unavailable)"
    r"|\b(?:no|without)\s+(?:garage|off-street|on-site|onsite|dedicated|assigned)?\s*(?:parking|garage)\b(?!\s*fee)"
    r"|\bstreet parking only\b")


def furnished_or_short_term(text):
    if FURNISHED_RE.search(text) and not UNFURNISHED_RE.search(text):
        return "furnished"
    if SHORT_TERM_RE.search(text):
        return "short-term / corporate"
    return None


EXCLUDE_STREET_RE = re.compile(
    r"\b\d{1,5}[a-z]?\s+(?:(?:n|s|north|south)\.?\s+)?(?:"
    + "|".join(re.escape(x) for x in CRITERIA.get("exclude_streets", [])) + r")\b")
NOB = CRITERIA["nob_hill"]
STREET_NO_RE = re.compile(
    r"\b(\d{1,5})(?:\s*-\s*\d{1,5})?[a-z]?\s+(sacramento|clay|washington|jackson|pacific|broadway"
    r"|pine|bush|sutter|post|geary|" + "|".join(NOB["first_number_north_of_california"]) + r")\b")
# Block numbers from Van Ness east; higher ones are in Pacific Heights.
CROSS_STREET_MAX = 1700
CALIFORNIA_RE = re.compile(r"\b(\d{3,4})\s+california\b")
LEASED_RE = re.compile(r"\b(?:leased|rented|no longer available|off[ -]market)\b")
SOUTH_STREETS = {"pine", "bush", "sutter", "post", "geary"}


def nob_hill_side(where, lat=None, lon=None):
    """'north' or 'south' of California St, 'on' its south side, or None if unknown.
    Uses the street address first (more exact than a Craigslist pin), then the pin."""
    m = STREET_NO_RE.search(where.lower())
    if m:
        num, street = int(m.group(1)), m.group(2)
        first_north = NOB["first_number_north_of_california"].get(street)
        if first_north is not None:
            return "north" if num >= first_north else "south"
        if num < CROSS_STREET_MAX:
            return "south" if street in SOUTH_STREETS else "north"
    m = CALIFORNIA_RE.search(where.lower())
    if m and int(m.group(1)) < CROSS_STREET_MAX:
        return "north" if int(m.group(1)) % 2 == 0 else "on"   # odd numbers = south side
    # Pins south of ~Market are Craigslist's default "San Francisco" pin, not a location.
    if lat is not None and lat > 37.780:
        (la1, lo1), (la2, lo2) = NOB["california_st_line"]
        edge = la1 + (lon - lo1) * (la2 - la1) / (lo2 - lo1)
        if abs(lat - edge) > 0.0004:      # ~45 m; closer than that a pin can't settle it
            return "north" if lat > edge else "south"
    return None


def has_word(phrase, text):
    return re.search(r"(?<![a-z])" + re.escape(phrase) + r"(?![a-z])", text) is not None


def named_excluded(label):
    """Excluded neighborhood named in the label, unless a target one is named as well."""
    bad = [x for x in EXCLUDE_HOODS if has_word(x, label)]
    if not bad:
        return None
    rest = label
    for x in sorted(bad, key=len, reverse=True):   # so "lower nob hill" isn't read as "nob hill"
        rest = rest.replace(x, " ")
    return None if any(n in rest for n in NEIGHBORHOODS) else bad[0]


def is_sausalito(*parts):
    blob = " ".join(p or "" for p in parts).lower()
    return any(has_word(n, blob) if n.isalpha() else n in blob for n in SAUS["names"])


def evaluate(item, d):
    """Return (tier, reasons, flags). tier is 'match', 'near' or 'reject'.

    hard  = never pushed (wrong place, scam, furnished, dealbreaker, too few beds)
    fails = criteria the listing clearly misses; normally a reject, with two exceptions:
            shared laundry on its own, and any single one of them in Cow Hollow
    open_ = must-haves the listing doesn't settle; pushed as a near-miss to confirm
    """
    hard, fails, open_, flags = [], [], [], []
    text = d["text"]
    attrs = d.get("attrs", "")
    body_low = d["body"].lower()
    hood = (d["hood"] or item.get("hood", "")).strip()
    price = d["price"] or item.get("price")
    title = (item.get("title", "") + " " + d["header"]).lower()
    where = f"{d['address']} {title}".lower()
    lat, lon = d.get("lat"), d.get("lon")
    beds = d["beds"]
    label = hood
    if hood in AMBIGUOUS_LABELS:
        hood = label = ""          # let the pin or the text decide

    # ---- Location
    sausalito = is_sausalito(hood, d["address"], title)
    in_box = lat is not None and any(a <= lat <= b and c <= lon <= e for a, b, c, e in AREA_BOXES)
    cow_hollow = False
    if not sausalito:
        by_label = any(n in hood for n in NEIGHBORHOODS)
        bad = named_excluded(f"{label} {title}")
        if bad:
            hard.append(f"excluded neighborhood ({bad})")
        elif by_label or in_box:
            if not by_label:
                flags.append("in your area by map pin")
        elif not hood or hood in GENERIC_HOODS:
            if any(n in f"{title} {body_low[:400]}" for n in NEIGHBORHOODS):
                flags.append("neighborhood from description; confirm")
            else:
                hard.append(f"neighborhood '{hood or 'unknown'}'")
        else:
            hard.append(f"neighborhood '{hood}'")

        on_nob_pin = lat is not None and 37.780 < lat < 37.797 and -122.4222 < lon < -122.404
        if "nob hill" in f"{hood} {title}" or on_nob_pin or d.get("zip") == "94109":
            side = nob_hill_side(where, lat, lon)
            if side == "south":
                hard.append("Nob Hill south of California St")
            elif side == "on":
                open_.append("on California St itself (south side)")
            elif side is None:
                if "nob hill" in f"{hood} {title}":
                    open_.append("Nob Hill: confirm it's north of California St")
                else:
                    flags.append("confirm it's north of California St")

        a, b, c, e = COW["box"]
        if lat is not None:
            cow_hollow = a <= lat <= b and c <= lon <= e
        else:   # Craigslist's "marina / cow hollow" label alone doesn't say which
            cow_hollow = "cow hollow" in f"{title} {body_low[:400]}" or hood == "cow hollow"
    if EXCLUDE_STREET_RE.search(where):
        hard.append("on Van Ness")
    if LEASED_RE.search(title):
        hard.append("already leased")

    # ---- Beds and size
    if re.search(r"\b(junior|jr\.?)\s*(1|one)", title) or "studio" in title:
        hard.append("junior 1BR / studio")
    min_beds = SAUS["min_beds"] if sausalito else min(CRITERIA["beds"])
    for rule in CRITERIA.get("building_rules", []):
        if any(m in f"{where} {body_low}" for m in rule["match"]):
            min_beds = max(min_beds, rule["min_beds"])
    if beds is None:
        if min_beds > 1:
            hard.append(f"needs {min_beds}+ bd, none listed")
    elif beds < min_beds or beds > max(CRITERIA["beds"]):
        hard.append(f"{beds} bd")
    sqft, src = d["sqft"], ""
    if sqft is None and d.get("known_sizes"):     # the landlord's site lists this building
        same = [z for p, z in d["known_sizes"] if p == price]
        if same:
            sqft, src = max(same), " per RentSFNow"
        else:
            flags.append("RentSFNow lists " + "/".join(str(z) for z in sorted({z for _, z in d["known_sizes"]}))
                         + " sq ft units in this building")
    if sqft is None:
        flags.append("size unstated")
    elif sqft < MIN_SQFT or (sqft == MIN_SQFT and (beds or 1) <= 1):
        fails.append(f"{sqft} sq ft{src}")

    # ---- Price
    cap = SAUS["max_price"] if sausalito else MAX_PRICE
    if price and price > cap:
        if cow_hollow and price <= COW["max_price"]:
            fails.append(f"${price:,} is over ${cap:,}")
        else:
            hard.append(f"${price:,} is over ${cap:,}")

    # ---- Laundry: in-unit is required
    if any(k in text for k in IN_UNIT):
        pass
    elif any(k in text for k in SHARED_LAUNDRY):
        fails.append("shared laundry")
    else:
        open_.append("in-unit laundry not stated")

    # ---- Rent control: preferred/labelled, not required (since Dec 30, 2026)
    # Post text only: Craigslist's page chrome says "apartment" on every listing.
    rc = rent_control(f"{title} {body_low}", attrs)
    if rc == "yes":
        flags.append("rent-controlled ✅")
    elif rc == "no":
        flags.append("not rent-controlled")
    else:
        flags.append("rent control unconfirmed")

    # ---- Parking (real parking is a must-have)
    ptext, ruled_out = NO_PARKING_RE.subn(" ", text)
    has_parking = any(k in ptext for k in REAL_PARKING)
    if not has_parking and (ruled_out or "street parking" in text):
        fails.append("no real parking")
    elif ruled_out and not any(k in ptext for k in REAL_PARKING if k != "garage"):
        flags.append("ticked 'no parking' but mentions a garage; ask")
    elif not has_parking:
        flags.append("parking unclear")
    if re.search(r"parking[^.\n]{0,60}\$\s?\d{2,3}\b", text) or \
       re.search(r"\$\s?\d{2,3}\b[^.\n]{0,40}parking", text) or \
       re.search(r"parking[^.\n]{0,40}(additional|extra|separate)", text):
        flags.append("parking may cost extra")

    # ---- Unfurnished, long-term only
    kind = d.get("furnished") or furnished_or_short_term(f"{title} {attrs} {body_low}")
    if kind:
        hard.append(kind)

    # ---- Context
    if "dishwasher" not in text:
        flags.append("no dishwasher mentioned")
    if price and price > TARGET_PRICE:
        flags.append(f"over ${TARGET_PRICE:,} target")

    # ---- Dealbreakers and scam signals. Strong signals reject; weak ones are flagged.
    nope = [p for p in REJECT_PHRASES if p in f"{text} {where}"]
    if nope:
        hard.append("your dealbreaker: " + ", ".join(nope[:3]))
    if not d.get("trusted"):       # skipped for a landlord's own site
        bkey = min(beds if beds is not None else 1, 2)
        if price and price < SCAM_PRICE_FLOOR[bkey]:
            hard.append(f"scam: ${price:,} is far below market")
        if item.get("copy_of"):
            hard.append(f"scam: copy of a ${item['copy_of']:,} listing with the same title")
        # Post text only: the full page includes Craigslist's own safety tips
        # ("never use western union...", "your phone number"), which flagged real posts.
        post_low = (d["header"] + " " + d["body"]).lower()
        hits = [p for p in SCAM_PHRASES if p in post_low]
        if hits:
            hard.append("scam: mentions " + ", ".join(hits[:3]))
        weak = []
        if len(d["body"]) < 200:
            weak.append("very short description")
        if not d["address"] and not ADDRESS_RE.search(d["header"] + " " + d["body"]):
            weak.append("no address")
        below = bool(price and price < BELOW_MARKET[bkey])
        if below:
            weak.append("well below market price")
        if stale_dates(post_low):
            # Old open-house/availability dates = text copied from an old ad.
            if below:
                hard.append("scam: old ad text (stale dates) at a below-market price")
            else:
                weak.append("dates in the ad look old (may be copied)")
        if weak:
            flags.append("⚠️ verify before paying: " + "; ".join(weak))

    # ---- Verdict
    if hard:
        return "reject", hard + fails, flags
    if not fails and not open_:
        return "match", [], flags
    if fails:
        if cow_hollow and len(fails) == 1:
            pass
        elif fails == ["shared laundry"] and not open_:
            pass
        else:
            return "reject", fails, flags
    reasons = fails + open_
    if sausalito:
        reasons[0] = "Sausalito: " + reasons[0]
    elif cow_hollow and fails:
        reasons[0] = "Cow Hollow: " + reasons[0]
    return "near", reasons, flags


def building_key(address):
    """'1369 Hyde St near Washington' and '1369 Hyde #4' -> '1369 hyde'."""
    m = re.match(r"\s*(\d{1,5})(?:-\d+)?\s+([a-z0-9]+)", address.lower())
    return f"{m.group(1)} {m.group(2)}" if m else ""


REPEAT_DAYS = 30


def is_repeat(state, tier, reasons, d, price):
    """True if this place was already pushed lately. Big buildings repost the same
    units daily under new titles: a match repeats if the building, beds and price are
    the same; a near-miss if the building, beds and reason are."""
    b = building_key(d["address"])
    if not b:
        return False
    pushed = state.setdefault("pushed_places", {})
    cutoff = (datetime.now(timezone.utc) - timedelta(days=REPEAT_DAYS)).isoformat()
    for k in [k for k, ts in pushed.items() if ts < cutoff]:
        del pushed[k]
    key = f"{b}|{d['beds']}|{price if tier == 'match' else 'near ' + '; '.join(reasons)}"
    if key in pushed:
        return True
    pushed[key] = now_iso()
    return False


def evidence(d):
    """The words behind each verdict, for --dry-run."""
    out = []
    for name, keys in (("laundry", IN_UNIT + SHARED_LAUNDRY), ("parking", REAL_PARKING + ["street parking"])):
        for k in keys:
            i = d["text"].find(k)
            if i >= 0:
                out.append(f"{name}: …{d['text'][max(0, i - 50):i + len(k) + 40]}…")
    for name, rx in (("rent control", RC_YES_RE), ("built", YEAR_RE), ("furnished", FURNISHED_RE), ("term", SHORT_TERM_RE)):
        m = rx.search((d["attrs"] + " " + d["body"]).lower())
        if m:
            t = (d["attrs"] + " " + d["body"]).lower()
            out.append(f"{name}: …{t[max(0, m.start() - 60):m.end() + 50]}…")
    return [f"      {d['address']} pin={d['lat']},{d['lon']}"] + ["      " + o.replace("\n", " ") for o in out[:9]]


JSON_OUT = None        # the real stdout, once start_dry_run() has taken it over


def start_dry_run():
    """In a dry run stdout carries JSON lines only; the usual log goes to stderr."""
    global JSON_OUT
    JSON_OUT, sys.stdout = sys.stdout, sys.stderr


def emit(source, tier, reasons, flags, title, url, d, would_push=True):
    """One would-push listing as a JSON line. Fields are documented in README.md;
    add new ones if needed, but never rename or remove any."""
    if JSON_OUT is None:
        return
    print(json.dumps({
        "source": source, "tier": tier, "reasons": reasons, "flags": flags, "title": title,
        "price": d.get("price"), "beds": d.get("beds"), "sqft": d.get("sqft"),
        "neighborhood": d.get("hood") or None, "address": d.get("address") or None,
        "url": url, "would_push": would_push}, ensure_ascii=False), file=JSON_OUT, flush=True)


# Exit code for a dry run that couldn't read its source, so "no matches" and
# "couldn't check" look different to whatever is calling.
UNREADABLE = 2


def push_format(tier, reasons, title, msg):
    """Title, message, tags and priority, so near-misses never look like matches."""
    if tier == "near":
        return f"Near-miss: {title}", f"NEAR-MISS: {'; '.join(reasons)}\n{msg}", ["mag"], 3
    return title, msg, ["house"], 4


def log_tag(tier, reasons):
    return "+ MATCH" if tier == "match" else f"~ NEAR-MISS ({'; '.join(reasons)})"


# ---------------- notifications ----------------
def notify(topic, title, message, url=None, tags=None, priority=4, label="Open listing"):
    payload = {"topic": topic, "title": title[:250], "message": message,
               "priority": priority, "tags": tags or []}
    if url:
        payload["click"] = url
        payload["actions"] = [{"action": "view", "label": label, "url": url}]
    r = requests.post(NTFY_SERVER, json=payload, timeout=15)
    r.raise_for_status()


def send(args, topic, title, message, url=None, tags=None, priority=4, label="Open listing"):
    if args.dry_run or not topic:
        print(f"\n[NOTIFY] {title}\n{message}\n{url or ''}")
        return
    try:
        notify(topic, title, message, url, tags, priority, label)
    except requests.RequestException as e:
        print(f"  ! ntfy failed: {e}", file=sys.stderr)


# ---------------- state ----------------
def load_state():
    try:
        s = json.loads(STATE_FILE.read_text())
        s.setdefault("seen", {})
        s.setdefault("blocked_alerted", False)
        s.setdefault("fail_streak", 0)
        return s
    except (FileNotFoundError, json.JSONDecodeError):
        return {"seen": {}, "blocked_alerted": False, "fail_streak": 0}


def save_state(state):
    seen = state["seen"]
    if len(seen) > 3000:  # keep the newest 3000
        keep = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:3000]
        state["seen"] = dict(keep)
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")


# ---------------- main ----------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test-notify", action="store_true")
    ap.add_argument("--notify-existing", action="store_true")
    ap.add_argument("--recheck", action="store_true",
                    help="with --dry-run: judge every current post, even ones already seen")
    add_criteria_arg(ap)
    args = ap.parse_args()
    if args.dry_run:
        start_dry_run()
    if args.recheck and not args.dry_run:
        ap.error("--recheck only works with --dry-run (it would re-push old listings)")

    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic and not args.dry_run:
        print("NTFY_TOPIC is not set (add it as a GitHub secret). Use --dry-run to test locally.")
        sys.exit(1)

    if args.test_notify:
        send(args, topic, "Craigslist watcher test",
             "If you can read this, notifications work. You'll get new matching SF listings here.",
             tags=["house"])
        return

    state = load_state()
    if args.recheck and SIZES_FILE.exists():   # sizes from an rsfn_watch dry run just before
        state.setdefault("rsfn", {})["sizes"] = json.loads(SIZES_FILE.read_text())
    first_run = not state["seen"]

    search_url = f"{SEARCH_BASE}?{urlencode(SEARCH_PARAMS)}"
    print(f"Searching: {search_url}")
    r = None
    for attempt, wait in enumerate([0, 20, 60]):
        if wait:
            print(f"  retrying search in {wait}s (HTTP {r.status_code if r is not None else 'none'})")
            time.sleep(wait)
        r = get(search_url)
        if r is not None and r.status_code == 200:
            break
    items = parse_search(r.text, r.url) if (r is not None and r.status_code == 200) else []

    if not items:
        status = r.status_code if r is not None else "no response"
        state["fail_streak"] = state.get("fail_streak", 0) + 1
        print(f"No results parsed (HTTP {status}); failure streak {state['fail_streak']}.")
        if state["fail_streak"] >= ALERT_AFTER_FAILURES and not state["blocked_alerted"]:
            send(args, topic, "Craigslist watcher blocked for ~1 hour",
                 f"The last {state['fail_streak']} checks got HTTP {status}. Craigslist is blocking "
                 "GitHub's servers right now. It keeps retrying and will tell you when it recovers.",
                 url=search_url, tags=["warning"], priority=3, label="Open search")
            state["blocked_alerted"] = True
        if not args.dry_run:
            save_state(state)
        return UNREADABLE if args.dry_run else None
    if state["blocked_alerted"]:
        send(args, topic, "Craigslist watcher recovered",
             "Back to checking every 15 minutes.", tags=["white_check_mark"], priority=2)
    state["blocked_alerted"] = False
    state["fail_streak"] = 0
    print(f"Found {len(items)} posts on page 1.")

    # Sausalito / Marin City sit in Craigslist's North Bay section, so they need
    # their own search. A failure here never blocks the SF results.
    m = get(f"{MARIN_BASE}?{urlencode(MARIN_PARAMS)}")
    marin = parse_search(m.text, m.url) if (m is not None and m.status_code == 200) else []
    marin = [it for it in marin if is_sausalito(it["hood"], it["title"])]
    print(f"Found {len(marin)} Sausalito / Marin City posts.")
    items += marin

    live = {listing_key(it["url"]): it.get("price") for it in items}
    observed = []

    new = [it for it in items if args.recheck or listing_key(it["url"]) not in state["seen"]]
    print(f"{len(new)} new since last run.")
    kept = []
    for it in new:
        h = it.get("hood", "").strip()
        # Only skip clearly out-of-area labels ("oakland, ca", "mission district").
        # Vague SF labels like "richmond district" go on to the map-pin check.
        vague = any(v in h for v in ("richmond", "pacific", "presidio", "heights"))
        known = any(n in h for n in NEIGHBORHOODS) and not named_excluded(h)
        if h and h not in GENERIC_HOODS and not vague and not known and not is_sausalito(h, it["title"]):
            state["seen"][listing_key(it["url"])] = now_iso()
            print(f"  - skip (neighborhood '{h}'): {it['title']}")
        else:
            kept.append(it)
    new = kept

    if first_run and not args.notify_existing:
        for it in items:
            state["seen"][listing_key(it["url"])] = now_iso()
        send(args, topic, "Craigslist watcher is live",
             f"Tracking {len(items)} current posts. You'll get a push when a new one matches "
             f"(1–2 bd, ≤${TARGET_PRICE:,} target, {MIN_SQFT}+ sq ft, in-unit W/D, parking; rent control preferred).",
             tags=["house"], priority=3)
        if not args.dry_run:
            save_state(state)
        return

    # Scammers repost real listings at a fake low price with the same title.
    def norm_title(t):
        return re.sub(r"[^a-z0-9 ]", "", (t or "").lower()).strip()
    top_price = {}
    for it in items:
        k = norm_title(it["title"])
        if it.get("price") and k:
            top_price[k] = max(top_price.get(k, 0), it["price"])
    for it in new:
        hi = top_price.get(norm_title(it["title"]), 0)
        if it.get("price") and hi > 1.5 * it["price"]:
            it["copy_of"] = hi

    matches = nears = 0
    for i, it in enumerate(new if args.recheck else new[:MAX_DETAIL_FETCHES]):
        if i:
            time.sleep(random.uniform(1.5, 3.5))
        key = listing_key(it["url"])
        d = check_listing(it["url"])
        if d is None:
            print(f"  ? couldn't open {it['url']} (will retry next run)")
            continue
        state["seen"][key] = now_iso()
        if d["gone"]:
            print(f"  - gone: {it['title']}")
            continue

        observed.append({"id": key, "address": d["address"], "price": d["price"] or it.get("price"), "beds": d["beds"],
                         "sqft": d["sqft"], "hood": d["hood"] or it.get("hood"), "url": it["url"]})
        d["known_sizes"] = state.get("rsfn", {}).get("sizes", {}).get(building_key(d["address"]))
        tier, reasons, flags = evaluate(it, d)
        if args.dry_run and (tier != "reject" or len(reasons) == 1):
            print("\n".join(evidence(d)))
        if tier == "reject":
            print(f"  - skip ({'; '.join(reasons)}): {it['title']}")
            continue
        if is_repeat(state, tier, reasons, d, d["price"] or it.get("price")):
            print(f"  = repeat of a place already sent: {it['title']}")
            continue

        matches += tier == "match"
        nears += tier == "near"
        price = d["price"] or it.get("price")
        bits = [f"${price:,}" if price else "price?",
                f"{d['beds']} bd" if d["beds"] else None,
                f"{d['sqft']:,} sq ft" if d["sqft"] else None,
                d["hood"] or it.get("hood") or None]
        line1 = " · ".join(b for b in bits if b)
        msg = line1
        if d["address"]:
            msg += f"\n📍 {d['address']}"
        if flags:
            msg += "\n" + "\n".join(f"• {f}" for f in flags)
        title, msg, tags, prio = push_format(tier, reasons, it["title"] or d["header"], msg)
        send(args, topic, title, msg, url=it["url"], tags=tags, priority=prio)
        emit("craigslist", tier, reasons, flags, it["title"] or d["header"], it["url"],
             {**d, "price": price, "hood": d["hood"] or it.get("hood")})
        print(f"  {log_tag(tier, reasons)}: {it['title']} | {price or '?'} | {it['url']}")

    # Page 1 holds only the newest ~350 posts, so when it's full an older post can drop
    # off while still up. Only a short page proves that a missing post is gone.
    history.record("craigslist", observed, live, complete=len(items) < 300)
    print(f"Done. {matches} match(es), {nears} near-miss(es) sent.")
    if not args.dry_run:
        save_state(state)


if __name__ == "__main__":
    sys.exit(main())
