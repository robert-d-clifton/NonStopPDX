"""What "seasonal" means for a route: usual months from data/seasons.json (BTS records, not yet confirmed
by our flight tracking) until the Flight table has seen a whole season, which then wins."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from django.conf import settings

SEASONS_FILE = Path(settings.BASE_DIR) / "data" / "seasons.json"
GAP_DAYS = 30  # this long without flights before and after a run of flights makes it a whole season
MIN_FLIGHTS = 4  # fewer days flown than this is a stray flight or two, not a season
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

_cache: dict = {"mtime": None, "data": {}}


def load_seasons(path: Path = SEASONS_FILE) -> dict[tuple[str, str], dict]:
    """Entries by (iata, airline name), reread when the file changes."""
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return {}
    if _cache["mtime"] != mtime:
        rows = json.loads(path.read_text(encoding="utf-8"))["seasons"]
        _cache.update(mtime=mtime, data={(r["iata"], r["airline"]): r for r in rows})
    return _cache["data"]


def usual_text(entry: dict) -> str:
    if entry.get("text"):
        return entry["text"]
    first, last = entry["months"]
    return f"{MONTHS[first - 1]} to {MONTHS[last - 1]}"


@dataclass
class Season:
    text: str           # like "Nov to Apr"
    confirmed: bool     # True when our own flight tracking saw the whole season
    first: date | None = None
    last: date | None = None


def seen_season(dates: list[date], covered_since: date | None, today: date) -> tuple[date, date] | None:
    """The latest whole run of flights in our data: no flights for GAP_DAYS before it (inside our coverage)
    and none for GAP_DAYS after it."""
    if not dates or covered_since is None:
        return None
    dates = sorted(set(dates))
    runs, run = [], [dates[0]]
    for a, b in zip(dates, dates[1:]):
        if (b - a).days > GAP_DAYS:
            runs.append(run)
            run = []
        run.append(b)
    runs.append(run)
    whole = [(r[0], r[-1]) for r in runs if len(r) >= MIN_FLIGHTS
             and (r[0] - covered_since).days > GAP_DAYS and (today - r[-1]).days > GAP_DAYS]
    return whole[-1] if whole else None


def season_for(route, dates: list[date], covered_since: date | None, today: date) -> Season | None:
    """A seasonal route's season: what our flight tracking saw, else the hand kept usual months."""
    if route.kind == "year-round":
        return None
    seen = seen_season(dates, covered_since, today)
    if seen:
        f, l = seen
        return Season(f"{MONTHS[f.month - 1]} to {MONTHS[l.month - 1]}", True, f, l)
    entry = load_seasons().get((route.destination.iata, route.airline.name))
    return Season(usual_text(entry), False) if entry else None


def departure_dates(route) -> list[date]:
    """Portland dates of this route's departures, shared with routes of the same main airline there."""
    from .models import Flight
    main = route.airline.main
    return list(Flight.objects.filter(direction="departure", departed_at__isnull=False,
                                      route__destination=route.destination)
                .filter(route__airline__in=main.family())
                .order_by().values_list("local_date", flat=True).distinct())

