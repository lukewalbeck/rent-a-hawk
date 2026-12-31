# rent-a-hawk 🦅

Watches SF and Sausalito rental listings like a hawk: Craigslist, RentSFNow, landlords' AppFolio
pages, and Zillow/Trulia/Apartments.com/Zumper/Redfin alert emails.

## What counts as a match

`criteria.json` is the single source of truth, shared by all the watcher scripts, Claude's
scheduled checks and Muse's twice-daily checks.

**Must-haves**
- **Where:** North Beach, Telegraph Hill, Fisherman's Wharf, Russian Hill, Nob Hill **north of
  California St only**, Marina, Cow Hollow, Pacific Heights, Presidio Heights, Inner Richmond.
  Nothing on Van Ness Ave.
- 1–2 bd, ≤ $5,800 ($5,500 target), 700+ sq ft (1BRs must be *over* 700). No size listed passes,
  flagged "size unstated".
- In-unit washer/dryer.
- Real parking (not street-only; a fee is OK). Unfurnished, no corporate or short-term lets.
- **Sausalito / Marin City:** 2 bd minimum, same price cap, laundry and parking; rent control not needed.
- **Clay Park Tower (1890 Clay):** 2 bd only.

**Preferred, not required** (since Dec 30, 2026): rent-controlled — the listing says so, or
it's a multi-unit building from before June 1979 that isn't a condo or single-family home.
Condos / non-rent-controlled places can match; every push labels rent-control status.

**Near-misses** are pushed at lower priority, titled "Near-miss: …" with the reason first:
- in-unit laundry not stated
- shared laundry, if nothing else fails
- Nob Hill when the side of California St is unclear
- Cow Hollow places failing exactly one criterion (including price, up to $6,200)

## Zillow / Trulia / Apartments.com alerts (email_watch.py)

Your saved searches on those sites email you instantly. Each run, rent-a-hawk reads new
alert emails over Gmail IMAP (**read-only** — it never marks mail read, moves or deletes
anything), pulls out each listing, drops clear misses, and de-dupes the same place across
sites. The rest are logged, and Claude's hourly check opens and verifies each one before
pushing it (set `PUSH_FROM_EMAIL = True` to push straight from the email instead).

Setup: add repo secrets `GMAIL_USER` (your Gmail address) and `GMAIL_APP_PASSWORD`
(create one at https://myaccount.google.com/apppasswords — needs 2-Step Verification).
The first run records alerts already in your inbox without pushing them.

## Craigslist watcher

Checks Craigslist every 15 minutes, opens every **new** post, and
pushes matches and near-misses to your phone. Free: GitHub Actions + ntfy. It runs two
searches: San Francisco, and Sausalito / Marin City. Laundry, parking and rent-control
status are read from each post's text, not Craigslist's checkboxes.

**Flags in the notification:** over $5,500 target · parking may cost extra · no dishwasher
mentioned · rent-controlled ✅ / not rent-controlled / rent control unconfirmed · size unstated · parking unclear · ⚠️ possible scam
(short description, no address, very low price, "wire money / out of town" language).

## Upcoming listings (predict.py)

Ranks the buildings in `watchlist.json`, plus any other unit with a dated listing in your
neighborhoods, by how likely they are to come up in the next 60 days.

**The scores say what to check first. They are not probabilities.** A "rented" date is inferred
from a listing disappearing, a 12-month lease is assumed, and tenants in rent-controlled
buildings often stay for years.

`score = 100 × fit × (0.75 × lease age + 0.25 × building turnover)`

- **Lease age** peaks 11–13 months after the unit last rented and halves every 6 months after that.
- **Turnover** is the share of the building's units that came up in the last 24 months.
- **Fit** is 1.0 for a match with `criteria.json`, 0.6 for a near-miss, 0.15 for a reject.

How it stays current:
- Every run adds what the watchers saw to `history.json`. `predictions.json` is rebuilt weekly.
- RentSFNow and AppFolio are read in full, so a unit missing for 2+ days is taken as rented; if it
  comes back within 30 days, that's undone. Craigslist shows only the newest ~350 posts and an email is
  a single sighting, so those give listing dates only.
- Tier A buildings are ranked. Tier B buildings are only watched for price drops.
- A Tier A building scoring 70+ sends one push, at most every 30 days (tracked in `pushed.json`).
- `--backfill` asks public pages for past rental dates, if their robots.txt allows it. On Dec 25, 2026
  Redfin refused every request (HTTP 405), so the past dates come from `watchlist.json`, looked up
  by hand with a source for each. To add more, append to a building's `events` and change `researched`.

## For Muse / automation

Run from the repo root with Python 3.10+ and `pip install -r requirements.txt`. JSON goes to stdout
and the log to stderr. Field names are stable: new fields may be added, but none are renamed or removed.

| Command | What it does | Exit code |
|---|---|---|
| `python predict.py --json` | Prints `predictions.json`. Changes nothing. | 0 |
| `python predict.py --building "1515 Greenwich"` | Prints one building's history, score and evidence as JSON. Changes nothing. | 0, or 1 if unknown |
| `python predict.py --backfill` | Refreshes past listing dates (slow; each page at most every 30 days), then rebuilds predictions. | 0 |
| `python predict.py` | Rebuilds `predictions.json` and prints a summary. | 0 |
| `python cl_watch.py --dry-run` | Prints would-push listings as JSON lines. No push, no change to `seen.json`. | 0, or 2 if the source couldn't be read |
| `python email_watch.py --dry-run` | Same. Needs `GMAIL_USER` and `GMAIL_APP_PASSWORD`; without them, exits 2. | 0 or 2 |
| `python rsfn_watch.py --dry-run` | Same. | 0 or 2 |
| `python appfolio_watch.py --dry-run` | Same. | 0 or 2 |

- A dry run covers only listings that are **new since the last saved run**, so no output with exit code 0
  means nothing new. Add `--recheck` to judge everything listed now (not available for `email_watch.py`).
- Every script above accepts `--criteria FILE` (default `criteria.json`) to try out other criteria.
  With a custom file, `predict.py --json` ranks from scratch instead of printing the saved file.
- `criteria.json` is the source of truth for the search. Read it from here; don't keep a copy.
- `history.json` units may carry an optional `verified_outcomes` array, hand-verified facts
  from Muse's checks: `{date, outcome, detail, source}` where outcome is one of
  `match|near-miss|fail|unknown|scam|walked-away`. Additive only; predict.py ignores it.

**Run it remotely**, which rebuilds and commits `predictions.json`:

```bash
gh api -X POST repos/lukewalbeck/rent-a-hawk/actions/workflows/watch.yml/dispatches \
  -f ref=main -f 'inputs[mode]=predict'
```

Other modes: `backfill`, and `dry-run` (re-judges everything; read the JSON lines in the run's log).
Once the repo is private, the token needs *Actions: write* to run it and *Contents: read* to read the files.

**Dry-run line**, one listing per line (wrapped here):

```json
{
 "source": "rentsfnow",
 "tier": "near",
 "reasons": [
  "in-unit laundry not stated"
 ],
 "flags": [
  "rent-controlled ✅",
  "parking unclear",
  "no dishwasher mentioned",
  "over $5,500 target"
 ],
 "title": "52-56 Varennes #52",
 "price": 5750,
 "beds": 2,
 "sqft": 850,
 "neighborhood": "north beach",
 "address": "52-56 Varennes #52",
 "url": "https://www.rentsfnow.com/apartments/rental/52-56-varennes-52",
 "would_push": true
}
```

- `source`: `craigslist`, `email`, `rentsfnow` or `appfolio`
- `tier`: `match` or `near`; `reasons` says why a near-miss isn't a match (empty for a match)
- `flags`: things to ask about
- `would_push`: false for `email`, because Claude's hourly check verifies those before pushing
- `price`, `beds`, `sqft`, `neighborhood`, `address`: null when not given

**predictions.json** (one of each entry shown):

```json
{
 "schema_version": 1,
 "generated_at": "2026-12-26T00:02:53+00:00",
 "horizon_days": 60,
 "caveat": "Scores rank what to check first; they are not probabilities. Rented dates are inferred from listings disappearing, 12-month leases are assumed, and rent-controlled tenants often stay well past month 12.",
 "predictions": [
  {
   "address": "3101 Laguna St",
   "unit": "204",
   "building": "3101 Laguna",
   "tier": "A",
   "score": 40.4,
   "confidence": "medium",
   "beds": 2,
   "sqft": null,
   "last_rent": 4995,
   "months_since_last_rented": 20.6,
   "next_window": [
    "2027-03-08",
    "2027-05-08"
   ],
   "fit": "match",
   "fit_reasons": [],
   "evidence": {
    "last_date": "2025-04-07",
    "last_date_type": "removed",
    "listings_last_24_months": 3,
    "sources": [
     "https://www.redfin.com/CA/San-Francisco/3101-Laguna-St-94123/unit-204/home/195222443"
    ],
    "notes": [
     "Listing disappeared 2025-04-07; assumed rented then"
    ]
   },
   "suggested_action": "Look up the manager's page, and email to ask what's coming up",
   "rank": 1
  }
 ],
 "listed_now": [
  {
   "address": "3101 Laguna St",
   "unit": "205B",
   "building": "3101 Laguna",
   "tier": "A",
   "beds": 2,
   "rent": 6995,
   "listed": "2026-11-28",
   "confirmed_live": false,
   "fit": "reject",
   "fit_reasons": [
    "$6,995 is over $5,800"
   ],
   "sources": [
    "https://www.zillow.com/homedetails/3101-Laguna-St-205B-San-Francisco-CA-94123/466830340_zpid/"
   ]
  }
 ],
 "price_drops": []
}
```

- `tier` is the watchlist tier (`A`), or null for a unit outside the watchlist. `fit` is `match`, `near` or
  `reject` against `criteria.json`.
- `confidence`: `medium` = a listing was seen to end; `low` = only a start date, or an approximate one;
  `none` = nothing dated, listed so the building isn't forgotten.
- `next_window`: the next 11–13 month stretch, when a new listing is most likely.
- `listed_now`: watchlist units that are up already. `confirmed_live` is false if that rests on a
  listing date from the last 45 days rather than a source the watchers can poll.
- `price_drops`: watchlist rents lowered in the last 30 days: `address`, `unit`, `building`, `tier`,
  `old_rent`, `new_rent`, `date`, `sources`.

`--building` returns `schema_version`, `caveat`, `building` (facts from `watchlist.json`), `score` (the highest),
`predictions` (as above, without `rank`) and `history` (that building's raw units from `history.json`).

## Setup (about 10 minutes, from a computer)

1. **Phone:** install **ntfy** from the App Store. Tap **+** and subscribe to a topic with a
   long random name (e.g. `rah-` plus 16 random letters/numbers). (Anyone who knows the name can read it.)
2. **GitHub:** create a new repo (`rent-a-hawk`; see *Cost / limits* on public vs. private) and upload these files,
   keeping the `.github/workflows/watch.yml` path:
   ```bash
   cd rent-a-hawk
   git init && git add . && git commit -m "Craigslist watcher"
   git branch -M main
   git remote add origin git@github.com:<you>/rent-a-hawk.git
   git push -u origin main
   ```
3. **Secret:** repo **Settings → Secrets and variables → Actions → New repository secret**
   - Name: `NTFY_TOPIC` — Value: your topic name from step 1.
4. **Test:** **Actions** tab → *craigslist-watch* → **Run workflow** → mode `test-notify`.
   You should get a push within a few seconds.
5. **Start:** run it once more with mode `normal`. The first run just records what's already
   posted and sends "watcher is live" (use `notify-existing` instead if you want the current
   matches too). After that it runs on its own.

## Tweaking

Edit `criteria.json`, commit and push; the next run uses the new settings. Keys starting with
`_` explain the rule next to them. To preview a change without sending anything, run the
workflow with mode `dry-run`: it re-judges every current listing and prints the verdicts. To test a
copy locally: `python cl_watch.py --dry-run --criteria my-criteria.json`.

## Cost / limits

- **Public or private?** While the repo is **public**, Actions minutes are free, but anyone can read your
  criteria, budget, and every listing seen, pushed or predicted. The ntfy topic and Gmail password stay
  secret either way.
- **Private** repos get 2,000 free Actions minutes a month. On Dec 25, 2026 this ran 96 times a day at about
  1.4 billed minutes each, roughly **4,100 a month**, so the free minutes would run out around mid-month.
  Before going private, change the cron-job.org schedule to every 30 minutes, 6am–11pm: about 1,500 a month.

## If you get "⚠️ Craigslist watcher can't read results"

Craigslist sometimes blocks cloud servers. Run it from your Mac instead (same alerts):
```bash
cd ~/rent-a-hawk && pip3 install -r requirements.txt
NTFY_TOPIC=your-topic python3 cl_watch.py --dry-run   # check it works
crontab -e
# add this line (every 15 min, 6am–11pm):
*/15 6-23 * * * cd ~/rent-a-hawk && NTFY_TOPIC=your-topic /usr/bin/python3 cl_watch.py >> watch.log 2>&1
```
(Only runs while the Mac is awake.) Then disable the GitHub workflow.

## Local commands

```bash
python cl_watch.py --dry-run          # print what it would send; doesn't save
python cl_watch.py --dry-run --recheck  # re-judge every current post, seen or not
python cl_watch.py --test-notify      # one test push (needs NTFY_TOPIC)
```
