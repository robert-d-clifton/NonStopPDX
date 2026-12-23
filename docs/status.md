# Where things stand (Dec 23, 2026)

A summary of the work from Nov 27 to Dec 23, 2026, so a new conversation can pick up from here. The
planning doc (linked in `CLAUDE.md`) holds the full plan and decisions; this file holds what was built
lately, what's still open, and what Robert is deciding next.

## Shipped in this stretch

All merged to `main`, newest first.

| Commit | What |
|---|---|
| 36f5425 | **Season months.** Seasonal routes' airline chips show usual months ("Seasonal, Nov to Apr") from `data/seasons.json`, hand kept from BTS records for 13 routes, with a note on the page that they aren't confirmed by our flight tracking. While a seasonal route flies, its line reads "In season now". Once the `Flight` table has seen a whole season (4 or more days flown, 30 quiet days before and after inside our coverage), those dates replace the file's months and the line reads "Last season Dec 2026 to Apr 2027" (`routes/seasons.py`). |
| 6235552 | **Inside PDX: Concourse E junction.** OpenStreetMap's outlines overlapped where E meets the main terminal. A `JOINS` list in `tools/build_terminal.py` gives both one straight end wall and survives rebuilds; a fix that stops matching is skipped with a warning. |
| f3f75eb | **Map panel starts at Portland.** Before anyone picks a dot: "Departing from", PDX in the flaps, Portland, and "84 nonstops, from Eugene at 106 miles to Frankfurt at 5,212." Airline pages say how many of PDX's nonstops that airline flies. |
| b26d49d | **Route verification from SWIM.** `Flight` table (kept for good), `ingest_swim` every hour on the scheduler, a Flights to review list in the admin (cargo likely, one off, possibly new), `Route.last_flown_on`, a line per airline on destination pages, a check on the departures board, `data/aircraft.json` (40 types). The weekly OpenSky pull is off (`OPENSKY_ENABLED=0`); its stored weekly counts were deleted Dec 6. |
| b8db02b | **Overrides can set `resumes`** (BNA and MCI on Alaska, back April 13, 2027). `data/swim_checks.json` holds `fleets` (Hawaiian flies under Alaska's call sign, told apart by A332, A321, A21N, B712) and `not_visible` (SeaPort files under tail numbers, which the collector drops). |
| e26ae63 | **SWIM summary.** `summarize_swim` reports days, times and aircraft per route and compares them with the route list. `data/swim_cargo.json` lists cargo call signs. |

The planning doc was updated on Dec 6 to match what shipped (route verification, SWIM, overrides,
architecture, decisions, where we left off).

## How the pieces run

* One Compose project: `db`, `web`, `scheduler`, `swim` (the FAA SWIM collector) and `tunnel` (Cloudflare
  Tunnel to nonstoppdx.com behind a Cloudflare Access login for testers).
* The scheduler syncs Wikipedia routes weekly and loads SWIM flights hourly. An hourly run takes about 8
  seconds; it logs a line starting `Read N files`.
* As of Dec 20: about 15,000 flights stored since Nov 16, roughly 430 to 480 a day; 103 routes verified,
  10 seasonal and off for now, 5 starting or coming back later, 2 can't verify (SeaPort), 1 not seen lately.
* Verification thresholds, chosen as defaults and still open to Robert: verified means flown in the last
  7 days; a year round route not seen in 14 days is flagged in the admin's route list and not shown on the
  site.

## Route facts worth remembering

* **Aeroméxico to MEX** returns January 21, 2027 (first PDX departure January 22). Wikipedia has it.
* **Volaris to MEX** is new; Wikipedia says it begins March 30, 2027. News only confirms "March 2027" for
  Portland, so the exact date and frequency are unconfirmed.
* **BNA and MCI on Alaska** are paused November 1, 2026 to April 13, 2027 (resumes overrides, review by
  April 20, 2027).
* **YVR on Alaska** is the one open gap: not flown once since tracking began. Probably a winter pause like
  the last two winters, but no source yet.
* **Fairbanks and Dallas Love** are labeled seasonal but have flown almost daily since mid November; left
  out of `data/seasons.json` so flight data tells their story.
* International seasonal routes (Cancún, Los Cabos, Puerto Vallarta, Frankfurt, Reykjavík, Calgary) have no
  season months: the BTS data we have is domestic only.

## Open and next

1. **Admin and usage plan, waiting on Robert.** Proposed: an admin dashboard (needs attention, data health,
   content, usage, and later invites and accounts), plus our own anonymous page view counts built into
   Django for when Cloudflare Access is turned off: page, time, referring site, device type and country;
   no IP addresses and no cookies; unique visitors per day from a hash with a secret that changes daily;
   raw views kept 90 days, daily totals kept for good; bots filtered. Robert's questions to answer:
   anonymous counts only, or per account usage for signed in users; the 90 day retention; and whether to
   write it into the planning doc and roadmap (suggested: build the counting first so history starts
   early). Note: this needs Django to see every request, which matters if the site ever moves to a static
   host.
2. Review the verification thresholds (7 and 14 days) and whether "not seen lately" routes show publicly.
3. Show usual days, times and aircraft on destination pages from the `Flight` table.
4. Not stored from SWIM yet: taxi times, cruise altitude, filed path and diversions (the parser doesn't
   read them).
5. BTS data in `data/bts/` stops at August 2026 and has no rebuild script yet.

## Practical notes

* Django commands run in the container: `docker compose run --rm web python manage.py <command>`.
  Django tests: `docker compose run --rm web python manage.py test routes`. Host tests:
  `python3 -m unittest discover -s tests`.
* `web` runs gunicorn with `--reload`, so code changes go live on save; the scheduler needs
  `docker compose restart scheduler` after code changes.
* Screenshots: Playwright and Chromium live in `.venv`; run with
  `PLAYWRIGHT_BROWSERS_PATH=$PWD/.venv/ms-playwright .venv/bin/python -I script.py`.
* Wikipedia's API rate limits bursts: list revisions in one call and batch content requests, with a pause.
* Terminal outlines: `python3 tools/build_terminal.py --offline` rebuilds from the cached OpenStreetMap
  download in `.cache/`.
