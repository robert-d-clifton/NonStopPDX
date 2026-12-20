"""Flight tracking data: load the SWIM collector's day files into Flight rows, match them to
routes, and work out what each route's verified line says.

The SWIM summary (sync/swim_summary.py) does the parsing and holds the matching rules
(cargo ranges, fleets, partners, airlines SWIM can't see); this module stores the result."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Count, Max
from django.utils import timezone

from sync import swim_summary as swim

from .models import Airline, Airport, Flight, Route, SyncRun

PACIFIC = ZoneInfo("America/Los_Angeles")
AIRCRAFT_FILE = swim.DATA_DIR / "aircraft.json"
RAW_DAYS_KEPT = 365
REMATCH_DAYS = 60
VERIFIED_DAYS = 7     # flown this recently counts as verified
STALE_DAYS = 14       # a year round route not seen this long is flagged for review
NEW_ROUTE_DEPARTURES = 4  # unmatched departures in REVIEW_WINDOW_DAYS that suggest a new route
REVIEW_WINDOW_DAYS = 28


def portland_today() -> date:
    return timezone.now().astimezone(PACIFIC).date()


# --------------------------------------------------------------------------
# Rules, read once per run
# --------------------------------------------------------------------------

@dataclass
class Rules:
    operators: dict[str, str]
    is_cargo: object
    fleet_airline: object
    partners: dict[str, str]
    not_visible: list[dict]
    iata_by_icao: dict[str, str]

    @classmethod
    def load(cls, iata_by_icao: dict[str, str] | None = None) -> "Rules":
        if iata_by_icao is None:
            from sync.opensky_departures import icao_to_iata
            from sync.pdx_routes import load_ourairports
            iata_by_icao = icao_to_iata(load_ourairports())
        checks, operators = swim.load_checks(), swim.load_operators()
        return cls(
            operators=operators,
            is_cargo=swim.cargo_matcher(swim.load_cargo()),
            fleet_airline=swim.fleet_matcher(checks["fleets"]),
            partners=swim.fleet_partners(checks["fleets"], operators),
            not_visible=checks["not_visible"],
            iata_by_icao=iata_by_icao,
        )

    def airline_name(self, f: swim.Flight) -> str:
        """Same order as the summary: the fleet that flies it, then the brand, then the operator."""
        return self.fleet_airline(f) or self.operators.get(f.major) or self.operators.get(f.operator) or f.operator


def load_aircraft(path: Path = AIRCRAFT_FILE) -> dict[str, dict]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))["aircraft"]


def not_visible_for(route: Route, rules_not_visible: list[dict]) -> dict | None:
    names = {route.airline.name, route.airline.main.name}
    iata = route.destination.iata
    return next((h for h in rules_not_visible if h["airline"] in names and h.get("iata", iata) == iata), None)


# --------------------------------------------------------------------------
# Ingest
# --------------------------------------------------------------------------

def files_to_read(swim_dir: Path, since: datetime | None) -> list[Path]:
    """Day files changed since the last good run, each with the day before it, since a flight's
    records can start in one UTC day's file and end in the next. Everything on the first run."""
    paths = swim.day_files(swim_dir)
    if since is None:
        return paths
    cutoff = since.timestamp() - 300
    picked = set()
    for i, p in enumerate(paths):
        if p.stat().st_mtime >= cutoff:
            picked.add(p)
            if i:
                picked.add(paths[i - 1])
    return sorted(picked)


def prune_raw_files(swim_dir: Path, today: date, keep_days: int = RAW_DAYS_KEPT) -> list[str]:
    """Delete day files older than a year. Flight rows stay for good."""
    removed = []
    for p in swim.day_files(swim_dir):
        try:
            day = date.fromisoformat(p.name[len("flights-"):-len(".xml.gz")])
        except ValueError:
            continue
        if (today - day).days > keep_days:
            p.unlink()
            removed.append(p.name)
    return removed


def _route_index() -> dict[tuple[str, str], Route]:
    """Active routes by (destination iata, main airline name)."""
    index = {}
    for r in Route.objects.filter(active=True).select_related("destination", "airline__parent"):
        index.setdefault((r.destination.iata, r.airline.main.name), r)
    return index


def _match(index: dict, partners: dict[str, str], iata: str, airline: Airline | None, name: str) -> Route | None:
    main = airline.main.name if airline else name
    route = index.get((iata, main))
    if route is None and partners.get(main):
        route = index.get((iata, partners[main]))
    return route


def flight_rows(flights: list[swim.Flight], rules: Rules) -> tuple[list[dict], set[str]]:
    """Field values for each flight worth keeping, and the refs dedupe dropped as refiled copies.

    Kept: flights that flew or were cancelled. Ones still to come are picked up on a later run."""
    every = {f.ref for f in flights if f.pdx_time()}
    kept = swim.dedupe(flights)
    dropped = every - {f.ref for f in kept}
    rows = []
    for f in kept:
        other = f.other_airport
        if other in ("", swim.PDX_ICAO) or not (f.flew or f.cancelled):
            continue
        departs = f.departs_pdx
        scheduled = (f.original_departure or f.scheduled_departure) if departs else (f.original_arrival or f.scheduled_arrival)
        rows.append({
            "source_ref": f.ref,
            "direction": "departure" if departs else "arrival",
            "airport_code": rules.iata_by_icao.get(other, other),
            "marketing_code": f.major[:3],
            "operator_code": f.operator[:3],
            "airline_name": rules.airline_name(f),
            "callsign": f.callsign[:10],
            "scheduled_at": scheduled,
            "departed_at": f.actual_departure,
            "arrived_at": f.actual_arrival,
            "local_date": f.pdx_time().date(),
            "aircraft": f.main_aircraft()[:4],
            "cancelled": f.cancelled and not f.flew,
            "cargo": rules.is_cargo(f.callsign),
        })
    return rows, dropped


@transaction.atomic
def store(rows: list[dict], dropped: set[str], rules: Rules) -> dict:
    """Upsert rows by source and source_ref. A field the new read left empty keeps its stored value,
    so a partial read (a flight split across two files) never erases what an earlier run knew."""
    airports = {a.iata: a for a in Airport.objects.all()}
    airlines = {a.name: a for a in Airline.objects.select_related("parent")}
    index = _route_index()
    existing = {f.source_ref: f for f in Flight.objects.filter(source="swim", source_ref__in=[r["source_ref"] for r in rows])}
    created, updated = [], []
    fields = ["direction", "airport", "airport_code", "marketing_code", "operator_code", "airline", "callsign",
              "scheduled_at", "departed_at", "arrived_at", "local_date", "aircraft", "cancelled", "route", "review"]
    for r in rows:
        airline = airlines.get(r["airline_name"])
        values = {
            "direction": r["direction"],
            "airport": airports.get(r["airport_code"]),
            "airport_code": r["airport_code"],
            "marketing_code": r["marketing_code"],
            "operator_code": r["operator_code"],
            "airline": airline,
            "callsign": r["callsign"],
            "scheduled_at": r["scheduled_at"],
            "departed_at": r["departed_at"],
            "arrived_at": r["arrived_at"],
            "local_date": r["local_date"],
            "aircraft": r["aircraft"],
            "cancelled": r["cancelled"],
            "route": None if r["cargo"] else _match(index, rules.partners, r["airport_code"], airline, r["airline_name"]),
            "review": "cargo" if r["cargo"] else "",
        }
        f = existing.get(r["source_ref"])
        if f is None:
            created.append(Flight(source="swim", source_ref=r["source_ref"], **values))
            continue
        for key, value in values.items():
            if value in (None, "") and key not in ("route", "review"):
                continue
            setattr(f, key, value)
        if f.departed_at:
            f.cancelled = False
        updated.append(f)
    Flight.objects.bulk_create(created, batch_size=1000)
    Flight.objects.bulk_update(updated, fields + ["updated_at"], batch_size=1000) if updated else None
    removed, _ = Flight.objects.filter(source="swim", source_ref__in=dropped).delete() if dropped else (0, None)
    return {"created": len(created), "updated": len(updated), "removed": removed}


def rematch(rules: Rules, today: date) -> int:
    """Match recent flights again (routes and overrides change), skipping cargo."""
    index = _route_index()
    changed = []
    recent = (Flight.objects.filter(local_date__gte=today - timedelta(days=REMATCH_DAYS))
              .exclude(review="cargo").select_related("airline__parent", "route"))
    for f in recent:
        name = f.airline.name if f.airline else rules.operators.get(f.marketing_code) or f.operator_code
        route = _match(index, rules.partners, f.airport_code, f.airline, name)
        if route != f.route:
            f.route = route
            changed.append(f)
    Flight.objects.bulk_update(changed, ["route"], batch_size=1000)
    return len(changed)


def review_unmatched(today: date) -> None:
    """Flag each unmatched flight: one off, or possibly new when its airline flew there regularly lately."""
    since = today - timedelta(days=REVIEW_WINDOW_DAYS)
    unmatched = Flight.objects.filter(route__isnull=True).exclude(review="cargo")
    busy = {
        (row["airport_code"], row["airline_id"], row["operator_code"])
        for row in unmatched.filter(direction="departure", departed_at__isnull=False, local_date__gte=since)
        .values("airport_code", "airline_id", "operator_code").annotate(n=Count("id"))
        if row["n"] >= NEW_ROUTE_DEPARTURES
    }
    for f in unmatched.only("id", "airport_code", "airline_id", "operator_code", "review"):
        review = "new" if (f.airport_code, f.airline_id, f.operator_code) in busy else "one-off"
        if f.review != review:
            Flight.objects.filter(pk=f.pk).update(review=review)
    Flight.objects.filter(route__isnull=False).exclude(review="").update(review="")


def update_last_flown() -> int:
    """Each route's last departure. Flights can't tell an airline from its regional brand (Delta and
    Delta Connection to SEA), so routes sharing a destination and main airline share the date."""
    latest = dict(Flight.objects.filter(direction="departure", departed_at__isnull=False, route__isnull=False)
                  .values_list("route").annotate(last=Max("local_date")))
    routes = list(Route.objects.select_related("airline__parent").only(
        "id", "last_flown_on", "destination_id", "airline__name", "airline__parent__name"))
    shared: dict[tuple, date] = {}
    for route in routes:
        if latest.get(route.pk):
            key = (route.destination_id, route.airline.main.name)
            shared[key] = max(shared.get(key, latest[route.pk]), latest[route.pk])
    changed = 0
    for route in routes:
        last = shared.get((route.destination_id, route.airline.main.name))
        if route.last_flown_on != last:
            Route.objects.filter(pk=route.pk).update(last_flown_on=last)
            changed += 1
    return changed


def ingest(swim_dir: Path = swim.SWIM_DIR, rules: Rules | None = None, everything: bool = False) -> SyncRun:
    started = timezone.now()
    today = portland_today()
    last = None if everything else SyncRun.objects.filter(kind="swim", ok=True).order_by("-started_at").first()
    paths = files_to_read(swim_dir, last.started_at if last else None)
    rules = rules or Rules.load()
    warnings = []
    flights = swim.load_flights(paths)
    rows, dropped = flight_rows(flights, rules)
    counts = store(rows, dropped, rules)
    counts["rematched"] = rematch(rules, today)
    review_unmatched(today)
    counts["routes_updated"] = update_last_flown()
    pruned = prune_raw_files(swim_dir, today)
    known = load_aircraft()
    if known:
        unknown = sorted({r["aircraft"] for r in rows if r["aircraft"] and r["aircraft"] not in known})
        if unknown:
            warnings.append("Aircraft types missing from data/aircraft.json: " + ", ".join(unknown))
    if pruned:
        warnings.append(f"Deleted {len(pruned)} raw day files older than a year")
    message = (f"Read {len(paths)} files: {counts['created']} new flights, {counts['updated']} updated, "
               f"{counts['removed']} refiled copies removed, {counts['rematched']} rematched, "
               f"{counts['routes_updated']} routes' last flown date changed")
    return SyncRun.objects.create(kind="swim", started_at=started, finished_at=timezone.now(), ok=True,
                                  routes=Flight.objects.count(), warnings=warnings, message=message)


# --------------------------------------------------------------------------
# What pages show
# --------------------------------------------------------------------------

@dataclass
class Check:
    state: str        # verified, not-yet, season, recent, stale, cant, none
    text: str         # the line on the page; empty when nothing shows
    public: bool = True


def _starts(route: Route) -> date | None:
    return swim.start_date({"begins": route.begins, "resumes": route.resumes})


def coverage_start() -> date | None:
    """The first Portland date flight tracking covers, or None before any flights are stored."""
    return Flight.objects.order_by("local_date").values_list("local_date", flat=True).first()


def check_for(route: Route, today: date, covered_since: date | None, not_visible: list[dict], season=None) -> Check:
    """The verified line for one route. Stale year round routes are flagged in the admin, not shown.
    season (routes.seasons.Season) adds last season's dates once our flight tracking has seen a whole one."""
    start = _starts(route)
    if start and start > today:
        word = "Starts" if route.begins else "Back"
        return Check("not-yet", f"{word} {start:%b} {start.day}, {start.year}")
    if not_visible_for(route, not_visible):
        return Check("cant", "Schedule from the airline")
    if covered_since is None:
        return Check("none", "", public=False)
    last = route.last_flown_on
    if last and (today - last).days <= VERIFIED_DAYS:
        lead = "In season now" if route.kind != "year-round" else "Verified"
        return Check("verified", f"{lead} · last flew {last:%A}, {last:%b} {last.day}")
    if route.kind != "year-round":
        if season and season.confirmed:
            return Check("season", f"Last season {season.first:%b %Y} to {season.last:%b %Y}")
        return Check("season", f"Last flew {last:%b} {last.day} · seasonal" if last else "")
    since = last or covered_since
    if (today - since).days >= STALE_DAYS:
        return Check("stale", f"Not seen since {since:%b} {since.day}" if last else
                     f"Not seen since tracking began {since:%b} {since.day}", public=False)
    return Check("recent", f"Last flew {last:%b} {last.day}" if last else "")
