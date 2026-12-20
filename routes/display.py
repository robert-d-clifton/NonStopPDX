"""How routes read on the site: short names, flight time estimates and service labels."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

SHORT_NAMES = {
    "HNL": "Honolulu", "LIH": "Lihue", "FRA": "Frankfurt", "CVG": "Cincinnati", "IAD": "Washington Dulles",
    "DCA": "Washington National", "BFI": "Seattle Boeing Field", "DFW": "Dallas Fort Worth", "MDW": "Chicago Midway",
    "ORD": "Chicago O'Hare", "SJD": "Los Cabos", "DAL": "Dallas Love Field",
}


def short_name(airport) -> str:
    return SHORT_NAMES.get(airport.iata) or airport.city.split(",")[0]


def short_airline(name: str) -> str:
    return name.replace(" Airlines", "").replace(" Air Lines", "")


def flight_minutes(miles: int | None) -> int | None:
    """A rough estimate until real schedules arrive: 480 mph plus half an hour, to the nearest 5 minutes."""
    if miles is None:
        return None
    return round((miles / 8 + 30) / 5) * 5


def hours_minutes(minutes: int | None) -> str:
    if minutes is None:
        return ""
    h, m = divmod(minutes, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def _month_day(text: str) -> str:
    try:
        return datetime.strptime(text.strip(), "%B %d, %Y").strftime("%b %-d")
    except ValueError:
        return text


@dataclass
class Service:
    label: str
    css: str  # yr, se or soon


def service_for(routes) -> Service:
    """Starting soon beats year round, which beats seasonal."""
    for r in routes:
        if r.begins:
            return Service("Starts " + _month_day(r.begins), "soon")
        if r.resumes:
            return Service("Back " + _month_day(r.resumes), "soon")
    if any(r.kind == "year-round" for r in routes):
        return Service("Year round", "yr")
    return Service("Seasonal", "se")


@dataclass
class BoardRow:
    airport: object
    name: str
    airlines: str
    miles: int | None
    flight: str
    service: Service
    region: object
    starting_soon: bool
    seasonal: bool
    verified: str = ""  # the verified line when any of its routes flew lately, set by the view


def board_rows(airports) -> list[BoardRow]:
    rows = []
    for a in airports:
        routes = list(a.active_routes)
        service = service_for(routes)
        rows.append(BoardRow(
            airport=a,
            name=short_name(a),
            airlines=", ".join(short_airline(r.airline.name) for r in routes),
            miles=a.distance_mi,
            flight=hours_minutes(flight_minutes(a.distance_mi)),
            service=service,
            region=a.region_group,
            starting_soon=service.css == "soon",
            seasonal=not any(r.kind == "year-round" for r in routes),
        ))
    return rows


KIND_LABELS = {"year-round": "Year round", "seasonal": "Seasonal", "charter": "Charter", "seasonal charter": "Seasonal charter"}


def route_note(route, season=None) -> str:
    """The kind of service, plus a start or return date when there is one, else its usual season."""
    label = KIND_LABELS.get(route.kind, route.kind)
    if route.begins:
        return f"{label}, starts {_month_day(route.begins)}"
    if route.resumes:
        return f"{label}, back {_month_day(route.resumes)}"
    if season:
        return f"{label}, {season.text}"
    return label


def map_intro(places: list[tuple[str, int | None]], total: int, airline: str = "") -> str:
    """The map panel's line before anyone picks a dot: how many nonstops, nearest to farthest.

    places holds (short name, miles). With an airline, it says how many of PDX's nonstops it flies."""
    known = sorted((m, n) for n, m in places if m is not None)
    count = len(places)
    if airline:
        lead = f"{airline} flies {count} of PDX's {total} nonstops" if count != total else f"{airline} flies all {total} of PDX's nonstops"
    else:
        lead = f"{count} nonstop{'s' if count != 1 else ''}"
    if len(known) >= 2:
        (near_mi, near), (far_mi, far) = known[0], known[-1]
        return f"{lead}, from {near} at {near_mi:,} miles to {far} at {far_mi:,}."
    if known:
        return f"{lead}, to {known[0][1]} at {known[0][0]:,} miles."
    return f"{lead}."


def google_flights_url(iata: str) -> str:
    from urllib.parse import quote
    return "https://www.google.com/travel/flights?q=" + quote(f"Nonstop flights from PDX to {iata}")
