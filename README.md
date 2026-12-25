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
- Rent-controlled: the listing says so, or it's a multi-unit building from before June 1979
  that isn't a condo or single-family home.
- Real parking (not street-only; a fee is OK). Unfurnished, no corporate or short-term lets.
- **Sausalito / Marin City:** 2 bd minimum, same price cap, laundry and parking; rent control not needed.
- **Clay Park Tower (1890 Clay):** 2 bd only.

**Near-misses** are pushed at lower priority, titled "Near-miss: …" with the reason first:
- rent control unconfirmed, or in-unit laundry not stated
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

Checks Craigslist every 15 minutes (6am–11pm Pacific), opens every **new** post, and
pushes matches and near-misses to your phone. Free: GitHub Actions + ntfy. It runs two
searches: San Francisco, and Sausalito / Marin City. Laundry, parking and rent control are
read from each post's text, not Craigslist's checkboxes.

**Flags in the notification:** over $5,500 target · parking may cost extra · no dishwasher
mentioned · rent-controlled ✅ · size unstated · parking unclear · ⚠️ possible scam
(short description, no address, very low price, "wire money / out of town" language).

## Setup (about 10 minutes, from a computer)

1. **Phone:** install **ntfy** from the App Store. Tap **+** and subscribe to a topic with a
   long random name (e.g. `rah-` plus 16 random letters/numbers). (Anyone who knows the name can read it.)
2. **GitHub:** create a new **private** repo (`rent-a-hawk`) and upload these files,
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
workflow with mode `dry-run`: it re-judges every current listing and prints the verdicts.

## Cost / limits

- Private repos get 2,000 free Actions minutes/month; this uses about 1,600. A **public**
  repo has no limit (code, criteria and seen/pushed listings become visible; the topic and Gmail password stay secret).
- GitHub's scheduler can run a few minutes late at busy times.
- Times are in UTC, so in summer (daylight time) the window shifts an hour later.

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
