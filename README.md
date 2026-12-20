# NonStopPDX

Explore every nonstop destination from Portland International Airport (PDX).

## Running the site

NonStopPDX is a Django site backed by PostgreSQL, run with Docker Compose. Everything runs in containers, so the host only needs Docker.

```sh
cp .env.example .env            # then fill in a secret key and a database password
docker compose up -d db
docker compose run --rm web python manage.py migrate
docker compose run --rm web python manage.py createsuperuser
docker compose run --rm web python manage.py sync_routes       # routes from Wikipedia into the database
docker compose run --rm web python manage.py import_stories    # stories/*.md into the database
docker compose up -d                                           # the site, plus the weekly scheduler
docker compose run --rm web python manage.py test              # all tests, against PostgreSQL
```

The site listens on `WEB_BIND` from `.env` (127.0.0.1:8000 unless you change it). The admin site is at `/admin/`.

| Service | What it does |
|---------|--------------|
| `db` | PostgreSQL 17, with its data in the `pgdata` volume |
| `web` | Django under gunicorn. The code folder is mounted, so changes show up without a rebuild. |
| `scheduler` | Runs `sync_routes` whenever the last good run is older than `SYNC_INTERVAL_HOURS`, and `ingest_swim` every hour (`SWIM_INGEST=1`). `sync_opensky` runs only with `OPENSKY_ENABLED=1`; it's kept off as a backup in case the SWIM feed ends. |

### Management commands

| Command | What it does |
|---------|--------------|
| `sync_routes` | Pulls Wikipedia and OurAirports into the database, applying overrides. Routes that disappear are turned off, not deleted. `--write-files` also refreshes `data/routes.json` and `data/routes.csv`. |
| `sync_opensky` | Stores a week of observed departures per destination. Needs the OpenSky settings in `.env`. Off since SWIM verification shipped. |
| `ingest_swim` | Loads the SWIM collector's day files into the `Flight` table (kept for good), matches each flight to a listed route with the same rules as `summarize_swim`, flags the rest for the admin's Flights to review list (cargo likely, one off, possibly new), updates each route's `last_flown_on`, and deletes raw day files older than a year. Reads only files changed since the last good run; `--all` rereads everything. Warns about aircraft types missing from `data/aircraft.json`. |
| `import_overrides` / `export_overrides` | `data/overrides.json` is the source of truth. Import loads it into the database; export writes admin site changes back so they can be committed. |
| `import_stories` / `export_stories` | The same, for `stories/*.md`. |
| `import_airlines` | Applies `data/airlines.json`: airline page addresses, codes, websites, and which regional brands (like United Express) belong to which airline. `sync_routes` runs it too. |
| `summarize_swim` | Reads the SWIM collector's files in `data/swim` and reports, for each route, the days, Portland times and aircraft it actually flew, then compares that with the active routes. Cargo call signs in `data/swim_cargo.json` are left out. `data/swim_checks.json` holds two kinds of hand kept rules: `fleets` (flights filed under one airline's call sign but flown by another, like Hawaiian's under Alaska's, told apart by aircraft type) and `not_visible` (airlines SWIM can't see, like SeaPort, listed as can't verify instead of not flown). The full summary goes to `data/raw/swim/`. Also runs on the host as `python3 -m sync.swim_summary`, against `data/routes.json`. |

Every sync run is recorded in the admin site under Sync runs, with its warnings.

## Data sync (proof of concept)

`sync/pdx_routes.py` builds the route dataset from free sources:

* **Routes:** the Passenger table in Wikipedia's [Portland International Airport](https://en.wikipedia.org/wiki/Portland_International_Airport) article. It's community maintained, usually current within days, and includes seasonal routes plus announced start and end dates.
* **Airports:** [OurAirports](https://ourairports.com/data/) for names, cities, countries and coordinates (cached in `.cache/` for a week).
* **IATA fallback:** Wikidata, only for destinations OurAirports doesn't link to a Wikipedia article.

It uses only the Python standard library, so there's nothing to install.

```sh
python3 -m sync.pdx_routes        # writes data/routes.json and data/routes.csv
python3 -m unittest discover -s tests -t .   # parser tests, no Django or network needed
```

### Output

`data/routes.json` has one entry per destination, sorted by distance from PDX:

```json
{
  "iata": "FRA",
  "city": "Frankfurt",
  "country": "DE",
  "distance_mi": 5212,
  "year_round": false,
  "international": true,
  "services": [{ "airline": "Condor", "kind": "seasonal" }]
}
```

`kind` is one of `year-round`, `seasonal`, `charter`, or `seasonal charter`. Services can also carry `begins`, `ends` or `resumes` dates as written on Wikipedia.

### Manual overrides

Sources lag reality now and then, like a seasonal route Wikipedia drops while it's paused. `data/overrides.json` lets you fix that by hand:

```json
{ "action": "add", "iata": "MSY", "airline": "Alaska Airlines", "kind": "seasonal",
  "reason": "Paused for the season, Wikipedia dropped it", "review_by": "2027-02-01" }
```

* `add` puts in a route the sources are missing. `remove` takes one out, for one airline or, with no `airline`, the whole destination.
* `set` changes the `kind` of a route Wikipedia already lists, for one airline. Use it when Wikipedia's label is wrong, like a seasonal route listed as year round:

  ```json
  { "action": "set", "iata": "AZA", "airline": "Allegiant Air", "kind": "seasonal",
    "reason": "BTS shows February to August flights only", "review_by": "2027-09-01" }
  ```

  A `set` can also give `resumes`, the date a paused route comes back, written the way Wikipedia writes it. The pages then show "Back Apr 13". Wikipedia's own date wins once it has one, and the run warns when it does or when the date has passed:

  ```json
  { "action": "set", "iata": "BNA", "airline": "Alaska Airlines", "resumes": "April 13, 2027",
    "reason": "Paused for the winter (AeroRoutes)", "review_by": "2027-04-20" }
  ```

* `reason` is required, so future you knows why it's there.
* Each run warns when an override looks stale: Wikipedia caught up, the route it changes is gone, or `review_by` has passed.
* Manual rows are marked `"source": "manual"` in the output, and a changed kind is marked `"kind_source": "manual"`, so the app can tell them apart.

### Known limits

* Wikipedia is crowd edited, so a bad edit can slip through. The output records the revision it came from.
* No schedules or frequencies yet. The free BTS T-100 data could add monthly flight counts later.

### Verified routes

Destination pages show a line for each airline, worked out from `Route.last_flown_on` (`routes/flights.py`):

| State | When | Line |
|---|---|---|
| Verified | Departed in the last 7 days | Verified · last flew Wednesday, Dec 2 |
| Not yet flying | Start or return date in the future | Back Apr 13, 2027 |
| Can't verify | Airline in `not_visible`, like SeaPort | Schedule from the airline |
| Off for the season | Seasonal, not flown in 7 days | Last flew Sep 30 · seasonal |
| Recent | Year round, last flew 8 to 13 days ago | Last flew Nov 26 |
| Not seen lately | Year round, not flown in 14 days or more | Not shown; flagged in the admin's route list |

Seasonal routes say "In season now" instead of "Verified" while they fly. Their airline chip shows the usual months ("Seasonal, Nov to Apr") from `data/seasons.json`, kept by hand from BTS records, with a note on the page that they aren't confirmed by our flight tracking yet. Once the Flight table has seen a whole season for a route (at least 4 days flown, with 30 quiet days before and after inside our coverage), those dates replace the file's months and the line reads "Last season Dec 2026 to Apr 2027" (`routes/seasons.py`).

The departures board marks destinations with a verified route with a check. Pages say "From flight tracking data" and never call it FAA data. Routes sharing a destination and main airline (Delta and Delta Connection) share the date, since the feed can't tell them apart.

### OpenSky departures check

Off since SWIM verification shipped (`OPENSKY_ENABLED=0`); the code and credentials stay as a backup.


`sync/opensky_departures.py` pulls the last seven complete UTC days of real PDX departures from the [OpenSky Network](https://opensky-network.org/) API and compares them to `data/routes.json`. It needs a free OpenSky API client, with `OPENSKY_CLIENT_ID` and `OPENSKY_CLIENT_SECRET` in a `.env` file at the project root.

```sh
python3 -m sync.opensky_departures   # needs data/routes.json, writes to data/raw/opensky/
```

Raw flights and the comparison stay in `data/raw/`, which git ignores.

OpenSky's arrival airports are estimates, and flights often get logged at a small airfield near the real destination. So the check only flags routes for a manual look against FlyPDX, and never adds or removes a route. It compares airports, not airlines. OpenSky's terms are noncommercial.

### Destination stories

Each destination has a story file in `stories/`, named by airport code. They start as placeholders and get written by hand over time. `stories/README.md` explains the fields.

```sh
python3 -m sync.seed_stories   # adds placeholders for new destinations, never overwrites
```

### Inside PDX

The Inside PDX page (`/inside/`) draws the terminal as a raised model and lists what's on each concourse. Three files feed it:

* `data/terminal.json`: building outlines, gates and places from OpenStreetMap, in meters around the main terminal. Rebuild it with `python3 tools/build_terminal.py` (add `--offline` to reuse the last download). Don't edit it by hand.
* `data/places.json`: shops, restaurants and services, copied by hand from FlyPDX's Shops, Dining & More list (never scraped), with an as of date shown on the page. Art, play areas and airline lounges still come from OpenStreetMap.
* `data/concourses.json`: which airlines use each concourse, kept by hand. Mark an airline `checked` once it's confirmed against FlyPDX; unchecked ones show as unconfirmed.

## Hosting

Test hosting is this Docker Compose project on a home server, reached at nonstoppdx.com through its own Cloudflare Tunnel. The tunnel dials out from the `tunnel` container, so no router ports are open. Cloudflare Access sits in front of it as the login while the site is in testing (the free plan allows 50 people); Django's own invite only accounts will take over from Access later. The LAN address keeps working alongside the domain.

To bring it up:

1. In Cloudflare Zero Trust, create a tunnel named `nonstoppdx` and copy its token into `.env` as `CLOUDFLARE_TUNNEL_TOKEN`.
2. Give the tunnel public hostnames `nonstoppdx.com` and `www.nonstoppdx.com`, both HTTP to `web:8000`.
3. Add an Access application (self hosted) for both hostnames, with a policy that allows the testers' emails.
4. In `.env`, add the domain to `DJANGO_ALLOWED_HOSTS` and `DJANGO_CSRF_TRUSTED_ORIGINS` (see `.env.example`) and set `DJANGO_DEBUG=0`.
5. Start it: `docker compose up -d web && docker compose --profile tunnel up -d tunnel`.

Before going public, the data licenses need another look, especially OpenSky's noncommercial terms.

## License and data credits

The code is under the [MIT License](LICENSE). That license doesn't cover the source data in `data/routes.json` and `data/routes.csv`, which keeps its own terms:

* **Route data** comes from the [Portland International Airport](https://en.wikipedia.org/wiki/Portland_International_Airport) article by Wikipedia contributors, under [CC BY SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). It has been parsed and reformatted, and combined with the airport data below. `data/routes.json` records the revision it came from. Changes we share to this data stay under the same license.
* **Airport data** comes from [OurAirports](https://ourairports.com/data/), which is public domain.
* **Terminal outlines, gates and places** in `data/terminal.json` come from [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors, under the [ODbL](https://opendatacommons.org/licenses/odbl/). The Inside PDX page credits them.
* **IATA fallback codes** come from [Wikidata](https://www.wikidata.org/), under [CC0](https://creativecommons.org/publicdomain/zero/1.0/).
