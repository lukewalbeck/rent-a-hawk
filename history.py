"""Per-unit listing history (history.json), shared by the watchers and predict.py.

Each watcher calls record() with what it saw. That goes to .observations.json (not
committed); `predict.py --update` folds it into history.json at the end of the run.

What the dates mean:
  listed_dates            days a unit was first seen (or reported) as listed
  rented_or_removed_date  INFERRED. The last day a listing was seen before it vanished.
                          Usually that means it rented, but landlords also withdraw,
                          pause and re-post listings.
  verified_outcomes       optional, hand-verified facts ({date, outcome, detail, source})
                          contributed by Muse's checks; predict.py ignores them.
"""
import json
import re
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

HERE = Path(__file__).parent
HISTORY_FILE = HERE / "history.json"
OBS_FILE = HERE / ".observations.json"
WATCHLIST_FILE = HERE / "watchlist.json"

GONE_AFTER_DAYS = {"craigslist": 3}   # posts lapse and get renewed, so wait longer
GONE_AFTER_DEFAULT = 2
RELIST_DAYS = 30    # back within this long = the rental fell through; undo the inference
SAME_LISTING_DAYS = 45

SUFFIX = {"st": "st", "street": "st", "ave": "ave", "avenue": "ave", "blvd": "blvd", "boulevard": "blvd",
          "way": "way", "ter": "ter", "terrace": "ter", "pl": "pl", "place": "pl", "ct": "ct", "court": "ct",
          "dr": "dr", "drive": "dr", "ln": "ln", "lane": "ln", "rd": "rd", "road": "rd", "aly": "aly", "alley": "aly"}
NOT_STREET = {"bath", "baths", "ba", "bed", "beds", "bd", "bds", "br", "sq", "sqft", "ft", "unit", "apt", "ste",
              "day", "days", "hour", "hours", "car", "month", "mo", "view", "photos", "studio"}
NUM_RE = re.compile(r"(\d{1,5})(?:-(\d{1,5}))?[a-z]?$")
ORDINAL_RE = re.compile(r"\d+(?:st|nd|rd|th)$")
UNIT_RE = re.compile(r"(?:[a-z]{1,3}-?)?\d{1,4}[a-z]?$|[a-z]$")


def today():
    return datetime.now(timezone.utc).date().isoformat()


def days_between(a, b):
    return (date.fromisoformat(b[:10]) - date.fromisoformat(a[:10])).days


# ---------------- addresses ----------------
def parse_address(s):
    """'000 sq ft 1369 Hyde St #4, San Francisco' -> ('1369 hyde', '4'), or None.

    The street suffix is dropped (RentSFNow omits it) except on numbered streets,
    where 6th St and 6th Ave are different places."""
    s = (s or "").lower()
    s = re.split(r"\b(?:san francisco|sausalito|marin city)\b|\bnear\b|@", s)[0]
    s = re.sub(r"#", " unit ", s)
    toks = [t for t in re.sub(r"[,.()|]| - ", " ", s).split() if not re.fullmatch(r"9[45]\d{3}", t)]
    for i, t in enumerate(toks[:-1]):
        m = NUM_RE.match(t)
        nxt = toks[i + 1]
        if not m or not int(m.group(1)) or nxt in NOT_STREET or not (ORDINAL_RE.match(nxt) or nxt[0].isalpha()):
            continue
        name, j, suffix = [], i + 1, ""
        while j < len(toks) and len(name) < 4:
            w = toks[j]
            if name and w in SUFFIX:
                suffix, j = SUFFIX[w], j + 1
                break
            if w in NOT_STREET or (w[0].isdigit() and not ORDINAL_RE.match(w)) or (name and UNIT_RE.match(w)):
                break
            name.append(w)
            j += 1
        if not name:
            continue
        if ORDINAL_RE.match(name[0]) and suffix:
            name.append(suffix)
        rest = [w for w in toks[j:] if w not in ("unit", "apt", "ste", "-")]
        unit = rest[0] if rest and UNIT_RE.match(rest[0]) else ""
        return f"{m.group(1)} {' '.join(name)}", unit
    return None


def parse_url(url):
    """(building, unit) from a listing URL in San Francisco or Sausalito, else None."""
    p = urlsplit(url)
    path = unquote(p.path).lower()
    if "redfin." in p.netloc:                  # /CA/San-Francisco/3101-Laguna-St-94123/unit-204/home/1
        m = re.match(r"/ca/(?:san-francisco|sausalito)/([^/]+)(?:/unit-([^/]+))?", path)
        if not m:
            return None
        got = parse_address(m.group(1).replace("-", " "))
        return (got[0], (m.group(2) or got[1])) if got else None
    m = re.search(r"/([^/]*?)-(?:san-francisco|sausalito)-ca\b(?:[^/]*?-unit-([a-z0-9]+))?", path)
    if not m:
        return None
    got = parse_address(m.group(1).replace("-", " "))
    return (got[0], (m.group(2) or got[1])) if got else None


def unit_key(building, unit, beds=None):
    """Listings that don't name a unit are pooled by bedroom count."""
    return f"{building}|{unit}" if unit else f"{building}|?{'' if beds is None else beds}bd"


# ---------------- storage ----------------
def load():
    try:
        h = json.loads(HISTORY_FILE.read_text())
    except FileNotFoundError:
        h = {}
    for k in ("units", "backfill", "unresolved_ids"):
        h.setdefault(k, {})
    h.setdefault("version", 1)
    return h


def save(h):
    HISTORY_FILE.write_text(json.dumps(h, indent=1, sort_keys=True) + "\n")


def record(source, units, live_ids=None, complete=False):
    """Called by the watchers. units: [{id, address, price, beds, sqft, hood, url}].
    complete=True means the source was read in full, so anything missing is gone.
    Otherwise a missing unit just stops counting as live, with no removal inferred.
    live_ids ({id: price}) lists what is still up when only new units have details."""
    try:
        obs = json.loads(OBS_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        obs = {}
    obs[source] = {"date": today(), "units": units, "complete": complete,
                   "live_ids": live_ids if live_ids is not None else {u["id"]: u.get("price") for u in units}}
    OBS_FILE.write_text(json.dumps(obs) + "\n")


def new_unit(building, unit):
    return {"address": building, "unit": unit, "first_seen": None, "last_seen": None, "listed_dates": [],
            "rented_or_removed_date": None, "removed_dates": [], "rent_history": [], "beds": None, "sqft": None,
            "hood": None, "source_urls": [], "sources": [], "live_on": {}}


def note(u, day, price=None, beds=None, sqft=None, hood=None, url=None, source=None):
    """Fold facts into a unit without touching its listed/removed dates."""
    u["first_seen"] = min(filter(None, (u["first_seen"], day)))
    u["last_seen"] = max(filter(None, (u["last_seen"], day)))
    for k, v in (("beds", beds), ("sqft", sqft), ("hood", hood)):
        if v is not None and v != "":
            u[k] = v
    if price:
        earlier = [r for r in u["rent_history"] if r[0] <= day]
        if not earlier or earlier[-1][1] != price:
            u["rent_history"] = sorted([r for r in u["rent_history"] if r != [day, price]] + [[day, price]])
    if url and url not in u["source_urls"]:
        u["source_urls"] = (u["source_urls"] + [url])[-8:]
    if source and source not in u["sources"]:
        u["sources"] = sorted(u["sources"] + [source])


def add_listed(u, day):
    if not any(abs(days_between(d, day)) <= SAME_LISTING_DAYS and not
               any(d <= r <= day for r in u["removed_dates"]) for d in u["listed_dates"]):
        u["listed_dates"] = sorted(set(u["listed_dates"] + [day]))


def add_removed(u, day):
    u["removed_dates"] = sorted(set(u["removed_dates"] + [day]))
    u["rented_or_removed_date"] = u["removed_dates"][-1]


def sighted(u, day):
    """Seen live. A quick return after a removal means it never rented."""
    r = u["rented_or_removed_date"]
    if r and not u["live_on"] and 0 <= days_between(r, day) <= RELIST_DAYS:
        u["removed_dates"].remove(r)
        u["rented_or_removed_date"] = u["removed_dates"][-1] if u["removed_dates"] else None
    add_listed(u, day)


def fold(h, obs):
    """Merge one run's observations. Returns how many units changed state."""
    changed = 0
    for source, o in obs.items():
        day = o["date"]
        for it in o["units"]:
            got = parse_address(it.get("address"))
            if not got and it.get("url"):
                got = parse_url(it["url"])
            if not got:
                continue
            u = h["units"].setdefault(unit_key(*got, it.get("beds")), new_unit(*got))
            sighted(u, day)
            note(u, day, it.get("price"), it.get("beds"), it.get("sqft"), it.get("hood"), it.get("url"), source)
            h["unresolved_ids"].pop(it["id"], None)
            if source != "email":           # an email is one sighting; it can't say "still up"
                changed += not u["live_on"]
                u["live_on"][f"{source}:{it['id']}"] = day
        if source == "email" or not o["live_ids"]:
            continue
        wait = GONE_AFTER_DAYS.get(source.split(":")[0], GONE_AFTER_DEFAULT)
        for u in h["units"].values():
            for lid, last in list(u["live_on"].items()):
                src, _, ident = lid.rpartition(":")
                if src != source:
                    continue
                if ident in o["live_ids"]:
                    u["live_on"][lid] = day
                    note(u, day, o["live_ids"][ident])
                elif days_between(last, day) >= wait:
                    del u["live_on"][lid]
                    if not u["live_on"] and o["complete"]:
                        add_removed(u, last)
                        changed += 1
    return changed


def seed_from_seen(h, seen):
    """One-time, read-only import of seen.json. It holds dates but no prices for email
    listings, and prices but no dates for RentSFNow and AppFolio."""
    for url, ts in seen.get("email", {}).get("listings", {}).items():
        got = parse_url(url)
        if got:
            u = h["units"].setdefault(unit_key(*got), new_unit(*got))
            add_listed(u, ts[:10])
            note(u, ts[:10], url=url, source="email")
    known = {k.split("|")[0] for k in h["units"]}
    for addr, ts in seen.get("email", {}).get("addrs", {}).items():
        got = parse_address(addr)
        if not got:
            continue
        # The city was never saved, so an address no San Francisco link confirms is marked.
        u = h["units"].setdefault(unit_key(*got), new_unit(*got))
        add_listed(u, ts[:10])
        note(u, ts[:10], source="email")
        if got[0] not in known:
            u["city_unverified"] = True
    sizes = seen.get("rsfn", {}).get("unit_sizes", {})
    for url, price in seen.get("rsfn", {}).get("seen", {}).items():
        got = parse_address(url.rstrip("/").rsplit("/", 1)[-1].replace("-", " "))
        if got:
            u = h["units"].setdefault(unit_key(*got), new_unit(*got))
            u["seed_price"] = int(price) if str(price).isdigit() else None
            u["sqft"] = u["sqft"] or (sizes.get(url) or [None] * 3)[2]
            if url not in u["source_urls"]:
                u["source_urls"].append(url)
            u["sources"] = sorted(set(u["sources"] + ["rentsfnow"]))
    for site, s in seen.get("appfolio", {}).items():
        for uid, price in s.get("seen", {}).items():
            h["unresolved_ids"][uid] = {"source": f"appfolio:{site}", "price": price}
    h["seeded_from_seen"] = today()


def add_event(h, building, unit, beds, ev, source):
    """One dated event from listing-history research: {date, event, price, approx}."""
    u = h["units"].setdefault(unit_key(building, unit, beds), new_unit(building, unit))
    if ev["event"] == "listed":
        add_listed(u, ev["date"])
    elif ev["event"] == "removed":
        add_removed(u, ev["date"])
    note(u, ev["date"], ev.get("price"), beds, ev.get("sqft"), url=ev.get("url"), source=source)
    if ev.get("approx"):
        u["approx_dates"] = sorted(set(u.get("approx_dates", []) + [ev["date"]]))


# ---------------- watchlist ----------------
def load_watchlist():
    """Buildings from watchlist.json, each with the set of building keys it covers."""
    w = json.loads(WATCHLIST_FILE.read_text())
    for tier in ("tier_a", "tier_b"):
        for b in w[tier]:
            m = re.match(r"(\d+)-(\d+) (.+)", b["address"])
            nums = range(int(m.group(1)), int(m.group(2)) + 1, 2) if m else [None]
            b["keys"] = {parse_address(f"{n} {m.group(3)}" if m else b["address"])[0] for n in nums}
            b["key"] = parse_address(b["address"])[0]
            b["tier"] = tier[-1].upper()
    return w
