import gzip
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from sync.swim_summary import (
    Flight, apply_record, cargo_matcher, clock, compare, dedupe, describe_days, fleet_matcher, fleet_partners, full_days,
    load_flights, round_to_five, summarize, weekday_pattern,
)

IATA = {"KPDX": "PDX", "KSEA": "SEA", "KCVG": "CVG", "KDEN": "DEN"}
OPERATORS = {"ASA": "Alaska Airlines", "QXE": "Horizon Air, for Alaska", "SKW": "SkyWest",
             "DAL": "Delta Air Lines", "UAL": "United Airlines", "FFT": "Frontier Airlines"}


def record(ref, msg_type, stamp, body="", acid="ASA100", airline="ASA", major="ASA", dep="KPDX", arr="KSEA"):
    return (f'<fdm:fltdMessage acid="{acid}" airline="{airline}" arrArpt="{arr}" depArpt="{dep}" '
            f'flightRef="{ref}" major="{major}" msgType="{msg_type}" sourceTimeStamp="{stamp}">'
            f'{body}</fdm:fltdMessage>\n')


def schedule(dep, arr, original_dep=None):
    original = f' originalDeparture="{original_dep}"' if original_dep else ""
    return (f'<nxcm:etd etdType="SCHEDULED" timeValue="{dep}"/><nxcm:eta etaType="SCHEDULED" timeValue="{arr}"/>'
            f'<nxcm:flightTimeData flightCreation="x"{original}/>'
            f'<nxcm:flightStatusAndSpec><nxcm:flightStatus>PLANNED</nxcm:flightStatus>'
            f'<nxcm:aircraftModel>B738</nxcm:aircraftModel></nxcm:flightStatusAndSpec>')


def departed(when):
    return f'<nxcm:etd etdType="ACTUAL" timeValue="{when}"/>'


def fold(*lines):
    flights = {}
    for line in lines:
        apply_record(flights, line)
    return flights


class FoldRecordsTests(unittest.TestCase):
    def test_records_fold_into_one_flight_by_reference(self):
        f = fold(
            record("1", "FlightModify", "2026-12-01T10:00:00Z", schedule("2026-12-01T16:05:00Z", "2026-12-01T17:00:00Z")),
            record("1", "departureInformation", "2026-12-01T16:20:00Z", departed("2026-12-01T16:18:00Z")),
        )["1"]
        self.assertTrue(f.flew)
        self.assertEqual(f.actual_departure, datetime(2026, 12, 1, 16, 18, tzinfo=timezone.utc))
        self.assertEqual(f.main_aircraft(), "B738")
        self.assertEqual(f.pdx_time().strftime("%H:%M"), "08:05")  # Portland time

    def test_original_schedule_wins_over_later_amendments(self):
        f = fold(record("1", "FlightModify", "2026-12-01T10:00:00Z",
                        schedule("2026-12-01T16:12:00Z", "2026-12-01T17:00:00Z", original_dep="2026-12-01T16:05:00Z")))["1"]
        self.assertEqual(f.pdx_time().strftime("%H:%M"), "08:05")

    def test_without_a_schedule_the_actual_time_is_rounded(self):
        f = fold(record("1", "departureInformation", "2026-12-01T16:20:00Z", departed("2026-12-01T16:18:00Z")))["1"]
        self.assertFalse(f.scheduled)
        self.assertEqual(f.pdx_time().strftime("%H:%M"), "08:20")

    def test_planned_flight_never_departed_did_not_fly(self):
        f = fold(record("1", "FlightModify", "2026-12-01T10:00:00Z", schedule("2026-12-01T16:05:00Z", "2026-12-01T17:00:00Z")))["1"]
        self.assertFalse(f.flew)

    def test_cancellation_is_noted(self):
        self.assertTrue(fold(record("1", "flightPlanCancellation", "2026-12-01T10:00:00Z"))["1"].cancelled)

    def test_unfinished_file_is_read_up_to_where_it_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "flights-2026-12-01.xml.gz"
            whole = record("1", "departureInformation", "2026-12-01T16:20:00Z", departed("2026-12-01T16:18:00Z"))
            data = gzip.compress((whole + whole.replace('flightRef="1"', 'flightRef="2"')).encode())
            path.write_bytes(data[: len(data) - 12])  # cut off like a file still being written
            refs = {f.ref for f in load_flights([path])}
        self.assertIn("1", refs)


class HelperTests(unittest.TestCase):
    def test_round_to_five(self):
        def at(m, s=0):
            return datetime(2026, 12, 1, 10, m, s, tzinfo=timezone.utc)
        self.assertEqual(round_to_five(at(17)), at(15))
        self.assertEqual(round_to_five(at(17, 30)), at(20))
        self.assertEqual(round_to_five(at(58)).hour, 11)

    def test_weekday_pattern_needs_half_of_each_weekday(self):
        first, last = date(2026, 11, 30), date(2026, 12, 13)  # two weeks from a Monday
        mondays = {date(2026, 11, 30), date(2026, 12, 7)}
        self.assertEqual(weekday_pattern(mondays | {date(2026, 12, 2)}, first, last), ["Mon", "Wed"])
        everyday = {date(2026, 11, 30 + i) if i < 1 else date(2026, 12, i) for i in range(14)}
        self.assertEqual(describe_days(weekday_pattern(everyday, first, last)), "daily")
        self.assertEqual(describe_days([]), "now and then")

    def test_full_days_leave_out_the_partial_first_and_last(self):
        flights = [Flight(ref="1", last_seen="2026-11-16T20:00:00Z"), Flight(ref="2", last_seen="2026-12-05T15:00:00Z")]
        self.assertEqual(full_days(flights), (date(2026, 11, 17), date(2026, 12, 4)))

    def test_cargo_ranges(self):
        is_cargo = cargo_matcher({"ASA": ["2600-2699"]})
        self.assertTrue(is_cargo("ASA2677"))
        self.assertFalse(is_cargo("ASA775"))
        self.assertFalse(is_cargo("QXE2660"))
        self.assertFalse(is_cargo("BAW26V"))

    def test_clock(self):
        self.assertEqual(clock("00:05"), "12:05 am")
        self.assertEqual(clock("14:30"), "2:30 pm")


def flown(ref, callsign, day, hour=16, major="ASA", operator=None, dep="KPDX", arr="KSEA", scheduled=True):
    when = datetime(2026, 12, day, hour, 5, tzinfo=timezone.utc)
    return Flight(ref=ref, callsign=callsign, operator=operator or callsign[:3], major=major, origin=dep,
                  destination=arr, original_departure=when if scheduled and dep == "KPDX" else None,
                  original_arrival=when if scheduled and arr == "KPDX" else None,
                  actual_departure=when, last_seen=when.isoformat())


class SummarizeTests(unittest.TestCase):
    def summary(self, flights, first=date(2026, 12, 1), last=date(2026, 12, 7), **kw):
        return summarize(flights, IATA, OPERATORS, first, last, **kw)

    def test_regional_flights_count_for_the_brand(self):
        s = self.summary([flown("1", "QXE2001", 1), flown("2", "SKW3001", 2)])
        [route] = s["routes"]
        self.assertEqual((route["iata"], route["airline"], route["departures"]), ("SEA", "Alaska Airlines", 2))
        self.assertEqual(route["operators"], {"QXE": 1, "SKW": 1})

    def test_unknown_brand_falls_back_to_the_operator(self):
        [route] = self.summary([flown("1", "FFT100", 1, major="ZZZ")])["routes"]
        self.assertEqual(route["airline"], "Frontier Airlines")

    def test_daily_flight_and_its_portland_time(self):
        [route] = self.summary([flown(str(d), "ASA100", d) for d in range(1, 8)])["routes"]
        [service] = route["out"]
        self.assertEqual((service["days_text"], service["time"], service["time_from"]), ("daily", "08:05", "schedule"))
        self.assertEqual((route["first_flown"], route["last_flown"], route["days_flown"]), ("2026-12-01", "2026-12-07", 7))

    def test_arrivals_are_kept_apart_from_departures(self):
        [route] = self.summary([flown("1", "ASA101", 1, dep="KSEA", arr="KPDX"), flown("2", "ASA100", 1)])["routes"]
        self.assertEqual((route["departures"], route["arrivals"]), (1, 1))

    def test_refiled_plan_counts_once(self):
        a, b = flown("1", "ASA100", 1), flown("2", "ASA100", 1)
        self.assertEqual(len(dedupe([a, b])), 1)
        self.assertEqual(self.summary([a, b])["routes"][0]["departures"], 1)

    def test_cargo_return_to_pdx_and_days_outside_the_window_are_left_out(self):
        s = self.summary(
            [flown("1", "ASA2677", 1, arr="KCVG"), flown("2", "ASA100", 1, arr="KPDX"), flown("3", "ASA100", 20)],
            is_cargo=cargo_matcher({"ASA": ["2600-2699"]}),
        )
        self.assertEqual(s["routes"], [])
        self.assertEqual(s["cargo"], [{"iata": "CVG", "operator": "Alaska Airlines", "departures": 1}])


class CompareTests(unittest.TestCase):
    def test_lines_up_flights_with_the_route_list(self):
        flights = [flown(str(d), "SKW3500", d, major="DAL", arr="KSEA") for d in range(1, 8)]
        flights += [flown(f"u{d}", "UAL200", d, major="UAL", arr="KDEN") for d in range(1, 8)]
        flights += [flown("f1", "FFT9", 3, major="FFT", arr="KDEN")]
        summary = summarize(flights, IATA, OPERATORS, date(2026, 12, 1), date(2026, 12, 7))
        listed = [
            {"iata": "SEA", "airline": "Delta Connection", "kind": "year-round"},
            {"iata": "CVG", "airline": "Allegiant Air", "kind": "seasonal"},
        ]
        c = compare(summary, listed, {"Delta Connection": "Delta Air Lines"})
        self.assertEqual([(r["iata"], r["airline"], r["listed_as"]) for r in c["verified"]],
                         [("SEA", "Delta Air Lines", ["Delta Connection"])])
        self.assertEqual([r["iata"] for r in c["listed_not_seen"]], ["CVG"])
        self.assertEqual([(r["iata"], r["airline"]) for r in c["flown_not_listed"]], [("DEN", "United Airlines")])
        self.assertEqual([(r["iata"], r["airline"]) for r in c["occasional_not_listed"]], [("DEN", "Frontier Airlines")])

    def test_route_that_starts_after_the_window_is_not_missing(self):
        summary = summarize([], IATA, OPERATORS, date(2026, 12, 1), date(2026, 12, 7))
        listed = [
            {"iata": "MEX", "airline": "Aeroméxico", "kind": "year-round", "resumes": "January 21, 2027"},
            {"iata": "HDN", "airline": "Alaska Airlines", "kind": "seasonal", "begins": "February 11, 2027"},
            {"iata": "BNA", "airline": "Alaska Airlines", "kind": "year-round", "begins": "November 1, 2026"},
        ]
        c = compare(summary, listed, {})
        self.assertEqual([(r["iata"], r["starts"]) for r in c["starts_later"]],
                         [("HDN", "2027-02-11"), ("MEX", "2027-01-21")])
        self.assertEqual([r["iata"] for r in c["listed_not_seen"]], ["BNA"])

    def test_route_swim_cannot_see_is_kept_apart(self):
        summary = summarize([], IATA, OPERATORS, date(2026, 12, 1), date(2026, 12, 7))
        listed = [{"iata": "BFI", "airline": "SeaPort Airlines", "kind": "year-round"},
                  {"iata": "RDM", "airline": "SeaPort Airlines", "kind": "seasonal"},
                  {"iata": "YVR", "airline": "Alaska Airlines", "kind": "year-round"}]
        c = compare(summary, listed, {}, not_visible=[{"airline": "SeaPort Airlines", "iata": "BFI", "reason": "x"}])
        self.assertEqual([(r["iata"], r["reason"]) for r in c["cant_verify"]], [("BFI", "x")])
        self.assertEqual([r["iata"] for r in c["listed_not_seen"]], ["RDM", "YVR"])
        c = compare(summary, listed, {}, not_visible=[{"airline": "SeaPort Airlines", "reason": "x"}])
        self.assertEqual([r["iata"] for r in c["cant_verify"]], ["BFI", "RDM"])


class FleetTests(unittest.TestCase):
    def test_flights_count_for_the_airline_whose_aircraft_flies_them(self):
        hawaiian = fleet_matcher([{"operator": "ASA", "airline": "Hawaiian Airlines", "aircraft": ["A332"]}])
        flights = []
        for d in range(1, 8):
            a330 = flown(f"h{d}", "ASA813", d, arr="KSEA")
            a330.aircraft["A332"] += 1
            b737 = flown(f"a{d}", "ASA100", d, arr="KSEA")
            b737.aircraft["B39M"] += 1
            flights += [a330, b737]
        s = summarize(flights, IATA, OPERATORS, date(2026, 12, 1), date(2026, 12, 7), fleet_airline=hawaiian)
        self.assertEqual({(r["airline"], r["out"][0]["callsign"]) for r in s["routes"]},
                         {("Alaska Airlines", "ASA100"), ("Hawaiian Airlines", "ASA813")})

    def test_partner_flights_count_for_a_route_listed_under_the_other_airline(self):
        flights = [flown(f"h{d}", "ASA927", d, arr="KDEN") for d in range(1, 8)]
        for f in flights:
            f.aircraft["A21N"] += 1
        hawaiian = fleet_matcher([{"operator": "ASA", "airline": "Hawaiian Airlines", "aircraft": ["A21N"]}])
        s = summarize(flights, IATA, OPERATORS, date(2026, 12, 1), date(2026, 12, 7), fleet_airline=hawaiian)
        partners = fleet_partners([{"operator": "ASA", "airline": "Hawaiian Airlines"}], OPERATORS)
        c = compare(s, [{"iata": "DEN", "airline": "Alaska Airlines", "kind": "year-round"}], {}, partners=partners)
        self.assertEqual([(r["iata"], r["flown_by"]) for r in c["verified"]], [("DEN", "Hawaiian Airlines")])
        self.assertEqual(c["flown_not_listed"] + c["occasional_not_listed"], [])


if __name__ == "__main__":
    unittest.main()
