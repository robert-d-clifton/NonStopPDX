"""Summarize the SWIM collector's files into what each PDX route actually flew.

The collector (swim/) writes every kept flight record as one line of XML to
data/swim/flights-YYYY-MM-DD.xml.gz. One flight shows up in many records (plan,
amendments, times, departure, arrival), all sharing a flightRef. This module
folds those records back into flights, keeps the ones that really left (an
actual departure time), and groups them by route: which days of the week, at
what scheduled times in Portland, on what aircraft. It then lines that up
against our route list.

Only the standard library, so it runs on the host as well as in the web container:

    python3 -m sync.swim_summary            # compares against data/routes.json
    python manage.py summarize_swim         # compares against the database

Derived from the FAA SWIM feed. Per the subscription terms, anything shown on
the site from this must not be described as FAA data.
"""

from __future__ import annotations

import gzip
import json
import re
import sys
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
SWIM_DIR = DATA_DIR / "swim"
RAW_DIR = DATA_DIR / "raw" / "swim"
OPERATORS_FILE = DATA_DIR / "swim_operators.json"
CARGO_FILE = DATA_DIR / "swim_cargo.json"
CHECKS_FILE = DATA_DIR / "swim_checks.json"
AIRLINES_FILE = DATA_DIR / "airlines.json"
ROUTES_FILE = DATA_DIR / "routes.json"

PDX_ICAO = "KPDX"
PACIFIC = ZoneInfo("America/Los_Angeles")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

ROOT_ATTRS_RE = re.compile(r'(\w+)="([^"]*)"')
TIME_ELEMENT_RE = re.compile(r"<nxcm:(etd|eta)\b([^>]*)/?>")
TIME_DATA_RE = re.compile(r"<nxcm:flightTimeData\b([^>]*)/?>")
AIRCRAFT_RE = re.compile(r"<nxcm:(?:flightAircraftSpecs|aircraftModel)\b[^>]*>([A-Z0-9]{2,4})<")
STATUS_RE = re.compile(r"<nxcm:flightStatus>(\w+)<")


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def round_to_five(moment: datetime) -> datetime:
    floor = moment.replace(minute=moment.minute - moment.minute % 5, second=0, microsecond=0)
    return floor + timedelta(minutes=5) if moment - floor >= timedelta(minutes=2, seconds=30) else floor


@dataclass
class Flight:
    """One flight leg to or from PDX, folded together from its records."""

    ref: str
    callsign: str = ""
    operator: str = ""          # who flies it, like SKW
    major: str = ""             # whose brand it flies under, like ASA
    origin: str = ""
    destination: str = ""
    original_departure: datetime | None = None   # the airline's published schedule
    original_arrival: datetime | None = None
    scheduled_departure: datetime | None = None  # the schedule as amended since
    scheduled_arrival: datetime | None = None
    actual_departure: datetime | None = None
    actual_arrival: datetime | None = None
    aircraft: Counter = field(default_factory=Counter)
    statuses: set = field(default_factory=set)
    cancelled: bool = False
    last_seen: str = ""         # sourceTimeStamp of the newest record, ISO text

    @property
    def departs_pdx(self) -> bool:
        return self.origin == PDX_ICAO

    @property
    def other_airport(self) -> str:
        return self.destination if self.departs_pdx else self.origin

    @property
    def flew(self) -> bool:
        return self.actual_departure is not None

    @property
    def scheduled(self) -> bool:
        """Whether the airline's schedule came through. Only airlines that share it with the FAA send one."""
        if self.departs_pdx:
            return bool(self.original_departure or self.scheduled_departure)
        return bool(self.original_arrival or self.scheduled_arrival)

    def pdx_time(self) -> datetime | None:
        """When the flight leaves or reaches PDX by the schedule, in Portland time.

        Falls back to the actual time, rounded to five minutes, when no airline schedule came through."""
        if self.departs_pdx:
            moment = self.original_departure or self.scheduled_departure
            actual = self.actual_departure
        else:
            moment = self.original_arrival or self.scheduled_arrival
            actual = self.actual_arrival or self.actual_departure
        if moment is None and actual is not None:
            moment = round_to_five(actual)
        return moment.astimezone(PACIFIC) if moment else None

    def main_aircraft(self) -> str:
        return self.aircraft.most_common(1)[0][0] if self.aircraft else ""


def read_lines(path: Path):
    """Lines of a day file. The file still being written ends short, so stop quietly there."""
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.endswith("\n"):
                    yield line
    except (EOFError, OSError, zlib.error):
        return


def apply_record(flights: dict[str, Flight], line: str) -> None:
    head = line.split(">", 1)[0]
    attrs = dict(ROOT_ATTRS_RE.findall(head))
    ref = attrs.get("flightRef")
    if not ref:
        return
    f = flights.get(ref)
    if f is None:
        f = flights[ref] = Flight(ref=ref)
    stamp = attrs.get("sourceTimeStamp", "")
    newer = stamp >= f.last_seen
    if newer:
        f.last_seen = stamp
        f.callsign = attrs.get("acid", f.callsign)
        f.operator = attrs.get("airline", f.operator)
        f.major = attrs.get("major", f.major)
        f.origin = attrs.get("depArpt") or f.origin
        f.destination = attrs.get("arrArpt") or f.destination

    msg_type = attrs.get("msgType", "")
    if msg_type == "flightPlanCancellation":
        f.cancelled = True

    for kind, body in TIME_ELEMENT_RE.findall(line):
        el = dict(ROOT_ATTRS_RE.findall(body))
        moment = parse_time(el.get("timeValue"))
        if not moment:
            continue
        time_type = el.get(f"{kind}Type")
        if kind == "etd" and time_type == "ACTUAL":
            # The departure message is the tower's own record; prefer it over later restatements.
            if msg_type == "departureInformation" or f.actual_departure is None:
                f.actual_departure = moment
        elif kind == "eta" and time_type == "ACTUAL":
            if msg_type == "arrivalInformation" or f.actual_arrival is None:
                f.actual_arrival = moment
        elif time_type == "SCHEDULED" and newer:
            if kind == "etd":
                f.scheduled_departure = moment
            else:
                f.scheduled_arrival = moment
    for body in TIME_DATA_RE.findall(line):
        el = dict(ROOT_ATTRS_RE.findall(body))
        if newer or f.original_departure is None:
            f.original_departure = parse_time(el.get("originalDeparture")) or f.original_departure
            f.original_arrival = parse_time(el.get("originalArrival")) or f.original_arrival

    for code in AIRCRAFT_RE.findall(line):
        f.aircraft[code] += 1
    f.statuses.update(STATUS_RE.findall(line))


def load_flights(paths: list[Path]) -> list[Flight]:
    flights: dict[str, Flight] = {}
    for path in paths:
        for line in read_lines(path):
            apply_record(flights, line)
    return list(flights.values())


def day_files(swim_dir: Path = SWIM_DIR) -> list[Path]:
    return sorted(swim_dir.glob("flights-*.xml.gz"))


def full_days(flights: list[Flight]) -> tuple[date, date] | None:
    """Portland dates the collector covered from start to finish.

    The first and last dates seen are partial (the collector started part way
    through one, and today is still running), so both are left out."""
    stamps = [f.last_seen for f in flights if f.last_seen]
    if not stamps:
        return None
    first = parse_time(min(stamps)).astimezone(PACIFIC).date() + timedelta(days=1)
    last = parse_time(max(stamps)).astimezone(PACIFIC).date() - timedelta(days=1)
    return (first, last) if first <= last else None


def cargo_matcher(ranges: dict[str, list[str]]):
    """A test for call signs in the hand kept cargo ranges, like {"ASA": ["2600-2699"]}."""
    spans = {op: [tuple(int(n) for n in r.split("-")) for r in rs] for op, rs in ranges.items()}

    def is_cargo(callsign: str) -> bool:
        m = re.match(r"^([A-Z]{3})(\d+)$", callsign or "")
        return bool(m) and any(lo <= int(m.group(2)) <= hi for lo, hi in spans.get(m.group(1), []))
    return is_cargo


def dedupe(flights: list[Flight]) -> list[Flight]:
    """One flight per call sign, direction and Portland date.

    A refiled flight plan can start a new flightRef for the same trip; keep the one that flew."""
    best: dict[tuple, Flight] = {}
    for f in flights:
        when = f.pdx_time()
        if not when:
            continue
        key = (f.callsign, f.origin, f.destination, when.date())
        held = best.get(key)
        if held is None or (f.flew and not held.flew) or (f.flew == held.flew and f.last_seen > held.last_seen):
            best[key] = f
    return list(best.values())


def weekday_pattern(dates: set[date], first: date, last: date) -> list[str]:
    """Weekdays a flight usually runs: flown on at least half of that weekday's dates in the window."""
    offered = Counter()
    d = first
    while d <= last:
        offered[d.weekday()] += 1
        d += timedelta(days=1)
    flown = Counter(d.weekday() for d in dates)
    return [WEEKDAYS[i] for i in range(7) if offered[i] and flown[i] * 2 >= offered[i]]


def describe_days(days: list[str]) -> str:
    if len(days) == 7:
        return "daily"
    if not days:
        return "now and then"
    return " ".join(days)


def summarize(flights: list[Flight], iata_by_icao: dict[str, str], operators: dict[str, str],
              first: date, last: date, is_cargo=lambda callsign: False,
              fleet_airline=lambda flight: None) -> dict:
    """Group flights that flew between first and last (Portland dates) by route and direction.

    operators maps a three letter airline code to its name; a flight is filed under the
    brand it flies for (major), or its operator when the brand code isn't one we know.
    fleet_airline names the airline that really flies a flight filed under another's
    call sign (see fleet_matcher), or returns None.
    Cargo call signs are counted apart and left out of the routes."""
    by_callsign: dict[tuple, list[Flight]] = defaultdict(list)
    cancelled, cargo = Counter(), Counter()
    for f in dedupe(flights):
        when = f.pdx_time()
        if not (first <= when.date() <= last) or f.other_airport in ("", PDX_ICAO):
            continue
        other = iata_by_icao.get(f.other_airport, f.other_airport)
        airline = fleet_airline(f) or operators.get(f.major) or operators.get(f.operator) or f.operator
        direction = "out" if f.departs_pdx else "in"
        if not f.flew:
            if f.cancelled:
                cancelled[(other, airline, direction)] += 1
            continue
        if is_cargo(f.callsign):
            if f.departs_pdx:
                cargo[(other, operators.get(f.operator, f.operator))] += 1
            continue
        by_callsign[(other, airline, direction, f.callsign)].append(f)

    routes: dict[tuple, dict] = {}
    for (other, airline, direction, callsign), legs in by_callsign.items():
        route = routes.setdefault((other, airline), {
            "iata": other, "airline": airline, "departures": 0, "arrivals": 0, "days_flown": set(),
            "first_flown": None, "last_flown": None, "out": [], "in": [],
            "operators": Counter(), "aircraft": Counter(),
        })
        dates = {f.pdx_time().date() for f in legs}
        times = Counter(f.pdx_time().strftime("%H:%M") for f in legs)
        aircraft = Counter(f.main_aircraft() for f in legs if f.main_aircraft())
        days = weekday_pattern(dates, first, last)
        route["departures" if direction == "out" else "arrivals"] += len(legs)
        route["operators"].update(f.operator for f in legs)
        route["aircraft"].update(aircraft)
        if direction == "out":
            route["days_flown"] |= dates
        usual = times.most_common(1)[0][0]
        route[direction].append({
            "callsign": callsign,
            "flights": len(legs),
            "days": days,
            "days_text": describe_days(days),
            "time": usual,
            "time_from": "schedule" if all(f.scheduled for f in legs) else "actual, rounded",
            "other_times": sorted(t for t in times if t != usual),
            "aircraft": dict(aircraft.most_common()),
            "operator": Counter(f.operator for f in legs).most_common(1)[0][0],
        })

    out = []
    for (other, airline), route in sorted(routes.items()):
        for direction in ("out", "in"):
            route[direction].sort(key=lambda s: s["time"])
        flown = sorted(route.pop("days_flown"))
        route["days_flown"] = len(flown)
        route["first_flown"] = flown[0].isoformat() if flown else None
        route["last_flown"] = flown[-1].isoformat() if flown else None
        route["operators"] = dict(route["operators"].most_common())
        route["aircraft"] = dict(route["aircraft"].most_common())
        route["cancelled_out"] = cancelled.get((other, airline, "out"), 0)
        route["cancelled_in"] = cancelled.get((other, airline, "in"), 0)
        out.append(route)
    return {
        "first_day": first.isoformat(), "last_day": last.isoformat(), "days": (last - first).days + 1,
        "routes": out,
        "cargo": [{"iata": k[0], "operator": k[1], "departures": n} for k, n in sorted(cargo.items())],
    }


def fleet_matcher(fleets: list[dict]):
    """A fleet_airline for summarize: the airline named by the first fleets entry whose
    operator and aircraft type match the flight."""
    rules = [(r["operator"], set(r["aircraft"]), r["airline"]) for r in fleets]

    def fleet_airline(flight: Flight) -> str | None:
        aircraft = flight.main_aircraft()
        return next((name for op, types, name in rules if flight.operator == op and aircraft in types), None)
    return fleet_airline


def fleet_partners(fleets: list[dict], operators: dict[str, str]) -> dict[str, str]:
    """Each fleets airline paired with the airline whose call sign it flies under, both ways."""
    pairs = {}
    for r in fleets:
        filer = operators.get(r["operator"], r["operator"])
        pairs[r["airline"]], pairs[filer] = filer, r["airline"]
    return pairs


def compare(summary: dict, listed: list[dict], main_airline: dict[str, str], regular: int = 4,
            not_visible: list[dict] | None = None, partners: dict[str, str] | None = None) -> dict:
    """Line up what flew against the route list, at the main airline level.

    listed holds {"iata", "airline", "kind"} and may add "begins" or "resumes", the
    Wikipedia date text. main_airline maps a brand, like Delta Connection, to its main
    airline. A route needs regular departures to count as flown; fewer are usually
    charters, diversions or aircraft being moved. A listed route that hasn't flown and
    starts or comes back after the window goes under starts_later, and one SWIM can't
    see (not_visible, by airline and optionally iata) under cant_verify, not listed_not_seen.
    partners pairs airlines that fly for each other (see fleet_partners): a listed route
    with no flights of its own counts its partner's flights there, marked with flown_by,
    and those flights aren't reported as unlisted."""
    def hidden(iata: str, rows: list[dict]) -> dict | None:
        names = {r["airline"] for r in rows}
        return next((h for h in not_visible or []
                     if h["airline"] in names and h.get("iata", iata) == iata), None)

    flown = {(r["iata"], r["airline"]): r for r in summary["routes"] if r["departures"]}
    listed_keys: dict[tuple, list[dict]] = {}
    for r in listed:
        listed_keys.setdefault((r["iata"], main_airline.get(r["airline"], r["airline"])), []).append(r)
    window_end = date.fromisoformat(str(summary["last_day"]))

    partners = partners or {}
    used_by_partner: set[tuple] = set()
    verified, few, not_seen, starts_later, cant_verify, not_listed, occasional = [], [], [], [], [], [], []
    for key, rows in sorted(listed_keys.items()):
        route = flown.get(key)
        entry = {"iata": key[0], "airline": key[1], "listed_as": sorted({r["airline"] for r in rows}),
                 "kind": sorted({r["kind"] for r in rows})}
        partner_key = (key[0], partners.get(key[1]))
        if not route and partner_key[1] and partner_key in flown:
            route = flown[partner_key]
            entry["flown_by"] = partner_key[1]
            used_by_partner.add(partner_key)
        if not route:
            start = next((d for d in sorted(filter(None, map(start_date, rows))) if d > window_end), None)
            if start:
                entry["starts"] = start.isoformat()
                starts_later.append(entry)
            elif rule := hidden(key[0], rows):
                entry["reason"] = rule["reason"]
                cant_verify.append(entry)
            else:
                not_seen.append(entry)
            continue
        entry.update(departures=route["departures"], last_flown=route["last_flown"])
        (verified if route["departures"] >= regular else few).append(entry)
    for key, route in sorted(flown.items()):
        if key in listed_keys or key in used_by_partner or (key[0], partners.get(key[1])) in listed_keys:
            continue
        entry = {"iata": key[0], "airline": key[1], "departures": route["departures"],
                 "callsigns": sorted({s["callsign"] for s in route["out"]}),
                 "operators": route["operators"], "last_flown": route["last_flown"]}
        (not_listed if route["departures"] >= regular else occasional).append(entry)
    return {"verified": verified, "few_departures": few, "listed_not_seen": not_seen,
            "starts_later": starts_later, "cant_verify": cant_verify, "flown_not_listed": not_listed, "occasional_not_listed": occasional}


def start_date(row: dict) -> date | None:
    """The date a listed route begins or comes back, from text like "January 21, 2027"."""
    text = row.get("begins") or row.get("resumes")
    if not text:
        return None
    try:
        return datetime.strptime(text.strip(), "%B %d, %Y").date()
    except ValueError:
        return None


def load_operators(path: Path = OPERATORS_FILE) -> dict[str, str]:
    """Airline names by three letter code, from the collector's own operators file."""
    return json.loads(path.read_text(encoding="utf-8"))["operators"]


def load_cargo(path: Path = CARGO_FILE) -> dict[str, list[str]]:
    """Cargo call sign ranges by operator. Kept apart from swim_operators.json, whose
    every three letter key the collector reads as an airline to keep."""
    return {op: spec["ranges"] for op, spec in json.loads(path.read_text(encoding="utf-8"))["cargo"].items()}


def load_checks(path: Path = CHECKS_FILE) -> dict:
    """The fleets and not_visible rules from swim_checks.json."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return {"fleets": data.get("fleets", []), "not_visible": data.get("not_visible", [])}


def load_main_airlines(path: Path = AIRLINES_FILE) -> dict[str, str]:
    """Brand name to main airline name, from airlines.json parents."""
    rows = json.loads(path.read_text(encoding="utf-8"))["airlines"]
    return {r["name"]: r["parent"] for r in rows if r.get("parent")}


def listed_from_routes_file(path: Path = ROUTES_FILE) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [{"iata": d["iata"], "airline": s["airline"], "kind": s["kind"],
             "begins": s.get("begins"), "resumes": s.get("resumes")}
            for d in data["destinations"] for s in d["services"]]


def run(listed: list[dict], swim_dir: Path = SWIM_DIR) -> dict:
    """Read every day file, summarize the full days, compare, and write the result to data/raw/swim/."""
    from sync.opensky_departures import icao_to_iata
    from sync.pdx_routes import load_ourairports

    paths = day_files(swim_dir)
    if not paths:
        raise SystemExit(f"No SWIM files in {swim_dir}")
    flights = load_flights(paths)
    window = full_days(flights)
    if not window:
        raise SystemExit("The SWIM files don't cover a full day yet")
    first, last = window
    checks, operators = load_checks(), load_operators()
    summary = summarize(flights, icao_to_iata(load_ourairports()), operators, first, last,
                        cargo_matcher(load_cargo()), fleet_matcher(checks["fleets"]))
    summary["comparison"] = compare(summary, listed, load_main_airlines(), not_visible=checks["not_visible"],
                                    partners=fleet_partners(checks["fleets"], operators))
    summary["source"] = "Derived from the FAA SWIM TFMS flight data feed"
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    out = RAW_DIR / f"summary_{first}_{last}.json"
    out.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    summary["file"] = str(out)
    return summary


def clock(hhmm: str) -> str:
    """24 hour time to a Portland style clock, like 2:05 pm."""
    h, m = (int(n) for n in hhmm.split(":"))
    return f"{(h % 12) or 12}:{m:02d} {'am' if h < 12 else 'pm'}"


def report(summary: dict) -> str:
    """A readable report of the comparison and every route's departures."""
    c = summary["comparison"]
    lines = [f"PDX flights from {summary['first_day']} to {summary['last_day']} ({summary['days']} days), Portland time", ""]
    lines.append(f"Verified: {len(c['verified'])} listed routes flew regularly")
    sections = [
        ("Listed, flew only a few times", c["few_departures"],
         lambda r: f"{r['iata']} {r['airline']}: {r['departures']}, last {r['last_flown']}"),
        ("Listed, not flown in this window", c["listed_not_seen"],
         lambda r: f"{r['iata']} {', '.join(r['listed_as'])} ({', '.join(r['kind'])})"),
        ("Listed, starts or comes back later", c["starts_later"],
         lambda r: f"{r['iata']} {', '.join(r['listed_as'])}: {r['starts']}"),
        ("Listed, can't verify with SWIM", c["cant_verify"],
         lambda r: f"{r['iata']} {', '.join(r['listed_as'])}"),
        ("Flown regularly, not listed", c["flown_not_listed"],
         lambda r: f"{r['iata']} {r['airline']}: {r['departures']} departures ({', '.join(r['callsigns'])})"),
        ("Flown now and then, not listed (charters, diversions, repositioning)", c["occasional_not_listed"],
         lambda r: f"{r['iata']} {r['airline']}: {r['departures']} ({', '.join(r['callsigns'])})"),
        ("Cargo, left out", summary["cargo"],
         lambda r: f"{r['iata']} {r['operator']}: {r['departures']} departures"),
    ]
    for title, rows, fmt in sections:
        if rows:
            lines.append(f"{title}:")
            lines += [f"  {fmt(r)}" for r in rows]
    lines.append("")
    for r in summary["routes"]:
        if not r["departures"]:
            continue
        lines.append(f"{r['iata']} {r['airline']}: {r['departures']} departures on {r['days_flown']} of "
                     f"{summary['days']} days, last {r['last_flown']}")
        for s in r["out"]:
            about = "" if s["time_from"] == "schedule" else "about "
            lines.append(f"    {about}{clock(s['time'])}  {s['days_text']}  {s['callsign']}  "
                         f"{'/'.join(s['aircraft'])}  ({s['flights']} flights)")
    return "\n".join(lines)


def main() -> int:
    summary = run(listed_from_routes_file())
    print(report(summary))
    print(f"\nWrote {summary['file']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
