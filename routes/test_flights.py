"""Flight tracking: SWIM day files into Flight rows, route matching, and the verified line.

The records follow the shape of real SWIM messages from the trial (Nov 17 to Dec 4, 2026):
an Alaska departure to SEA, an Alaska call sign in the Amazon cargo range to CVG, a
Frontier one off to DEN, and Hawaiian's A330 filed under Alaska's call sign."""

import gzip
import shutil
import tempfile
from datetime import date, timedelta
from pathlib import Path

from django.test import TestCase
from django.urls import reverse

from routes.flights import Rules, check_for, ingest, prune_raw_files
from routes.models import Airline, Airport, Flight, Route
from sync import swim_summary as swim

OPERATORS = {"ASA": "Alaska Airlines", "DAL": "Delta Air Lines", "EDV": "Endeavor, for Delta Connection",
             "FFT": "Frontier Airlines", "SQH": "SeaPort Airlines"}
ICAO = {"KSEA": "SEA", "KCVG": "CVG", "KDEN": "DEN", "PHNL": "HNL"}


def rules(**extra):
    fleets = [{"operator": "ASA", "airline": "Hawaiian Airlines", "aircraft": ["A332"]}]
    return Rules(operators=OPERATORS, is_cargo=swim.cargo_matcher({"ASA": ["2600-2699"]}),
                 fleet_airline=swim.fleet_matcher(fleets), partners=swim.fleet_partners(fleets, OPERATORS),
                 not_visible=extra.get("not_visible", [{"airline": "SeaPort Airlines", "reason": "tail numbers"}]),
                 iata_by_icao=ICAO)


def flight(ref, day, acid="ASA100", major="ASA", arr="KSEA", aircraft="B738", flew=True, hour=16):
    """The records of one PDX departure on Dec <day>, 2026: a schedule, then the tower's departure."""
    stamp = f"2026-12-{day:02d}T{hour - 6:02d}:00:00Z"
    dep = f"2026-12-{day:02d}T{hour:02d}:05:00Z"
    head = (f'<fdm:fltdMessage acid="{acid}" airline="{acid[:3]}" arrArpt="{arr}" depArpt="KPDX" '
            f'flightRef="{ref}" major="{major}" msgType="{{}}" sourceTimeStamp="{{}}">')
    lines = [head.format("FlightModify", stamp) +
             f'<nxcm:etd etdType="SCHEDULED" timeValue="{dep}"/><nxcm:flightTimeData originalDeparture="{dep}"/>'
             f'<nxcm:aircraftModel>{aircraft}</nxcm:aircraftModel></fdm:fltdMessage>\n']
    if flew:
        lines.append(head.format("departureInformation", f"2026-12-{day:02d}T{hour:02d}:20:00Z") +
                     f'<nxcm:etd etdType="ACTUAL" timeValue="2026-12-{day:02d}T{hour:02d}:18:00Z"/></fdm:fltdMessage>\n')
    return lines


class FlightIngestTests(TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        sea = Airport.objects.create(iata="SEA", city="Seattle", is_destination=True)
        hnl = Airport.objects.create(iata="HNL", city="Honolulu", is_destination=True)
        Airport.objects.create(iata="CVG", city="Cincinnati")
        alaska = Airline.objects.create(name="Alaska Airlines")
        delta = Airline.objects.create(name="Delta Air Lines")
        Airline.objects.create(name="Delta Connection", parent=delta)
        hawaiian = Airline.objects.create(name="Hawaiian Airlines")
        self.sea = Route.objects.create(destination=sea, airline=alaska)
        self.delta_sea = Route.objects.create(destination=sea, airline=delta)
        self.connection_sea = Route.objects.create(destination=sea, airline=Airline.objects.get(name="Delta Connection"))
        self.hnl = Route.objects.create(destination=hnl, airline=hawaiian)

    def write(self, day, *flights):
        with gzip.open(self.dir / f"flights-2026-12-{day:02d}.xml.gz", "at", encoding="utf-8") as fh:
            for lines in flights:
                fh.writelines(lines)

    def test_flights_are_stored_matched_and_flagged(self):
        self.write(2,
                   flight("1", 2),                                   # Alaska to SEA
                   flight("2", 2, acid="ASA2677", arr="KCVG"),       # Amazon cargo range
                   flight("3", 2, acid="FFT2914", major="FFT", arr="KDEN"),  # a one off
                   flight("4", 2, acid="ASA813", arr="PHNL", aircraft="A332"),  # Hawaiian under ASA
                   flight("5", 2, acid="ASA300", flew=False))        # never left, not kept
        run = ingest(self.dir, rules=rules(), everything=True)
        self.assertTrue(run.ok)
        self.assertEqual(Flight.objects.count(), 4)
        self.assertEqual(Flight.objects.get(callsign="ASA100").route, self.sea)
        self.assertEqual(Flight.objects.get(callsign="ASA813").route, self.hnl)
        self.assertEqual(Flight.objects.get(callsign="ASA2677").review, "cargo")
        self.assertEqual(Flight.objects.get(callsign="FFT2914").review, "one-off")
        self.assertEqual(Flight.objects.get(callsign="ASA100").local_date, date(2026, 12, 2))
        self.sea.refresh_from_db()
        self.assertEqual(self.sea.last_flown_on, date(2026, 12, 2))

    def test_rerun_updates_rows_instead_of_adding_more(self):
        self.write(2, flight("1", 2))
        ingest(self.dir, rules=rules(), everything=True)
        ingest(self.dir, rules=rules(), everything=True)
        self.assertEqual(Flight.objects.count(), 1)

    def test_a_partial_read_keeps_what_an_earlier_run_knew(self):
        self.write(2, flight("1", 2))
        ingest(self.dir, rules=rules(), everything=True)
        # The next day's file holds only a late record for the same flight, with no schedule.
        (self.dir / "flights-2026-12-02.xml.gz").unlink()
        self.write(3, flight("1", 2)[1:])
        ingest(self.dir, rules=rules(), everything=True)
        f = Flight.objects.get()
        self.assertIsNotNone(f.scheduled_at)
        self.assertEqual(f.aircraft, "B738")

    def test_regional_brand_route_shares_the_last_flown_date(self):
        self.write(2, flight("1", 2, acid="DAL400", major="DAL"))
        ingest(self.dir, rules=rules(), everything=True)
        self.connection_sea.refresh_from_db()
        self.assertEqual(self.connection_sea.last_flown_on, date(2026, 12, 2))

    def test_old_raw_files_are_pruned(self):
        self.write(2, flight("1", 2))
        (self.dir / "flights-2025-11-01.xml.gz").write_bytes(b"")
        removed = prune_raw_files(self.dir, date(2026, 12, 5))
        self.assertEqual(removed, ["flights-2025-11-01.xml.gz"])
        self.assertTrue((self.dir / "flights-2026-12-02.xml.gz").exists())


class CheckTests(TestCase):
    def setUp(self):
        self.today = date(2026, 12, 5)
        self.since = date(2026, 11, 17)
        self.sea = Airport.objects.create(iata="SEA", city="Seattle")
        self.alaska = Airline.objects.create(name="Alaska Airlines")

    def check(self, **fields):
        route = Route(destination=self.sea, airline=self.alaska, **fields)
        return check_for(route, self.today, self.since, [{"airline": "SeaPort Airlines", "reason": "x"}])

    def test_flown_this_week_is_verified(self):
        c = self.check(last_flown_on=date(2026, 12, 2))
        self.assertEqual((c.state, c.text), ("verified", "Verified · last flew Wednesday, Dec 2"))
        self.assertEqual(self.check(last_flown_on=date(2026, 11, 25)).state, "recent")  # 10 days ago

    def test_a_future_start_says_when(self):
        self.assertEqual(self.check(resumes="April 13, 2027").text, "Back Apr 13, 2027")
        self.assertEqual(self.check(begins="January 21, 2027").text, "Starts Jan 21, 2027")

    def test_seasonal_route_off_for_the_season(self):
        c = self.check(kind="seasonal", last_flown_on=date(2026, 9, 30))
        self.assertEqual((c.state, c.text), ("season", "Last flew Sep 30 · seasonal"))

    def test_year_round_route_not_seen_lately_is_flagged_not_shown(self):
        c = self.check(last_flown_on=date(2026, 11, 19))
        self.assertEqual(c.state, "stale")
        self.assertFalse(c.public)
        self.assertEqual(self.check(last_flown_on=date(2026, 11, 26)).text, "Last flew Nov 26")

    def test_airline_swim_cannot_see(self):
        seaport = Airline.objects.create(name="SeaPort Airlines")
        c = check_for(Route(destination=self.sea, airline=seaport), self.today, self.since,
                      [{"airline": "SeaPort Airlines", "reason": "x"}])
        self.assertEqual(c.text, "Schedule from the airline")

    def test_nothing_before_tracking_starts(self):
        route = Route(destination=self.sea, airline=self.alaska)
        self.assertEqual(check_for(route, self.today, None, []).state, "none")


class VerifiedLineOnPagesTests(TestCase):
    def setUp(self):
        sea = Airport.objects.create(iata="SEA", city="Seattle", is_destination=True, distance_mi=129)
        alaska = Airline.objects.create(name="Alaska Airlines")
        route = Route.objects.create(destination=sea, airline=alaska)
        yesterday = date.today() - timedelta(days=1)
        Flight.objects.create(source_ref="1", direction="departure", airport=sea, airport_code="SEA", callsign="ASA100",
                              local_date=yesterday, route=route)
        Route.objects.filter(pk=route.pk).update(last_flown_on=yesterday)

    def test_destination_page_and_board_show_it(self):
        page = self.client.get(reverse("routes:destination", args=["sea"])).content.decode()
        self.assertIn("Verified · last flew", page)
        self.assertIn("From flight tracking data.", page)
        self.assertNotIn("OpenSky", page)
        board = self.client.get(reverse("routes:home")).content.decode()
        self.assertIn('class="vf"', board)


class FlightAdminTests(TestCase):
    def test_flight_lists_and_route_list_open(self):
        from django.contrib.auth import get_user_model
        user = get_user_model().objects.create(email="admin@example.com", is_staff=True, is_superuser=True)
        self.client.force_login(user)
        sea = Airport.objects.create(iata="SEA", city="Seattle")
        alaska = Airline.objects.create(name="Alaska Airlines")
        Route.objects.create(destination=sea, airline=alaska, last_flown_on=date(2026, 11, 1))
        Flight.objects.create(source_ref="9", direction="departure", airport_code="DEN", callsign="FFT2914",
                              local_date=date(2026, 12, 2), review="one-off", aircraft="A21N")
        for name in ("admin:routes_flight_changelist", "admin:routes_flighttoreview_changelist",
                     "admin:routes_route_changelist"):
            page = self.client.get(reverse(name))
            self.assertEqual(page.status_code, 200, name)
        self.assertContains(self.client.get(reverse("admin:routes_flighttoreview_changelist")), "Airbus A321neo")


class SeasonTests(TestCase):
    def setUp(self):
        self.mia = Airport.objects.create(iata="MIA", city="Miami")
        self.alaska = Airline.objects.create(name="Alaska Airlines")

    def test_whole_season_needs_quiet_weeks_on_both_sides(self):
        from routes.seasons import seen_season
        since, today = date(2026, 11, 16), date(2027, 6, 30)
        winter = [date(2026, 12, 20) + timedelta(days=i) for i in range(0, 130, 2)]
        self.assertEqual(seen_season(winter, since, today), (date(2026, 12, 20), date(2027, 4, 27)))
        # flying since tracking began: its start isn't seen, so it isn't a whole season yet
        self.assertIsNone(seen_season([date(2026, 11, 17) + timedelta(days=i) for i in range(50)], since, today))
        # a stray flight or two isn't a season
        self.assertIsNone(seen_season([date(2027, 1, 5), date(2027, 1, 9)], since, today))
        # still flying lately: its end isn't seen
        self.assertIsNone(seen_season(winter, since, date(2027, 5, 1)))

    def test_usual_months_until_flight_tracking_sees_a_season(self):
        from routes.display import route_note
        from routes.seasons import season_for
        route = Route(destination=self.mia, airline=self.alaska, kind="seasonal")
        usual = season_for(route, [], date(2026, 11, 16), date(2026, 12, 20))
        self.assertEqual((usual.text, usual.confirmed), ("Nov to Apr", False))  # from data/seasons.json
        self.assertEqual(route_note(route, usual), "Seasonal, Nov to Apr")
        days = [date(2026, 12, 20) + timedelta(days=i) for i in range(120)]
        seen = season_for(route, days, date(2026, 11, 16), date(2027, 6, 30))
        self.assertEqual((seen.text, seen.confirmed), ("Dec to Apr", True))
        c = check_for(route, date(2027, 6, 30), date(2026, 11, 16), [], seen)
        self.assertEqual(c.text, "Last season Dec 2026 to Apr 2027")

    def test_seasonal_route_flying_now_says_in_season(self):
        route = Route(destination=self.mia, airline=self.alaska, kind="seasonal", last_flown_on=date(2026, 12, 19))
        c = check_for(route, date(2026, 12, 20), date(2026, 11, 16), [])
        self.assertEqual(c.text, "In season now · last flew Saturday, Dec 19")
