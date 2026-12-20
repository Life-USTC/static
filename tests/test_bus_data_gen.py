import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

from tools.bus_data_gen import DAYS, calendar_payload, generate_bus_data, project
from tools.bus_timetables import TABLES

STATIC = Path(__file__).resolve().parent.parent / "static"
CALENDAR = calendar_payload()


def runs(day: str) -> dict[int, list]:
    when = date.fromisoformat(day)
    key = (
        "sunday"
        if when.weekday() == 6
        else "saturday"
        if when.weekday() == 5
        else "weekday"
    )
    return {
        s["route"]["id"]: s["time"] for s in project(CALENDAR, when)[key + "_routes"]
    }


class BusDataGeneratorTest(unittest.TestCase):
    def test_generated_artifacts_match_reviewed_reference(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            generate_bus_data(Path(directory) / "bus_data_v3.json")
            for name in ("bus_data_v3.json", "bus_calendar_v1.json"):
                self.assertEqual(
                    (Path(directory) / name).read_bytes(), (STATIC / name).read_bytes()
                )
        v3 = json.loads((STATIC / "bus_data_v3.json").read_text())
        self.assertEqual(v3["serviceDate"], "2026-12-21")
        self.assertNotIn("weekend_routes", v3)
        self.assertEqual(v3["slotDates"]["saturday"], "2026-12-26")

    def test_referential_integrity_and_calendar_coverage(self) -> None:
        routes = {r["id"]: r for r in CALENDAR["routes"]}
        stops = {c["id"]: c for c in CALENDAR["campuses"]}
        self.assertEqual(len(routes), len(CALENDAR["routes"]))
        self.assertEqual(len(stops), len(CALENDAR["campuses"]))
        self.assertEqual([s["id"] for s in routes[5]["campuses"]], [2, 3, 4])
        self.assertEqual([s["id"] for s in routes[6]["campuses"]], [4, 3, 2])
        self.assertEqual([s["id"] for s in routes[15]["campuses"]], [9, 6, 5, 2, 1])
        self.assertEqual(stops[7]["name"], "太湖路园区")
        calendar = CALENDAR["calendar"]
        previous = date(2026, 7, 31)
        for window in calendar["windows"]:
            self.assertEqual(
                date.fromisoformat(window["from"]), previous + timedelta(days=1)
            )
            previous = date.fromisoformat(window["until"])
            for key in window["services"]:
                source = calendar["tables"][key]
                self.assertLessEqual(source["from"], window["from"])
                self.assertLessEqual(window["until"], source["until"])
                self.assertTrue(source["url"].startswith("https://"))
        self.assertEqual(previous, date(2027, 1, 15))
        for day in DAYS:
            for schedule in CALENDAR[day + "_routes"]:
                route = routes[schedule["route"]["id"]]
                self.assertEqual(schedule["route"], route)
                self.assertIn(schedule["table"], calendar["tables"])
                for row in schedule["time"]:
                    self.assertEqual(len(row), len(route["campuses"]))
                    self.assertTrue(row[0])

    def test_distinct_seasons_and_line_rollouts(self) -> None:
        self.assertEqual(runs("2026-07-31"), {})
        self.assertEqual(len(runs("2026-08-05")[7]), 4)
        self.assertEqual(runs("2026-08-29")[7][0][0], "08:45")
        self.assertNotIn(13, runs("2026-08-26"))
        self.assertEqual(runs("2026-08-27")[13][0][0], "09:10")
        self.assertEqual(runs("2026-08-29")[13][0], ["07:10", "07:40"])
        self.assertEqual(runs("2026-08-30")[13][0], ["11:30", "12:00"])
        self.assertEqual(len(runs("2026-08-31")[7]), 8)
        self.assertNotIn(16, runs("2026-09-17"))
        self.assertEqual(runs("2026-09-18")[16][0], ["07:35", "08:25"])
        self.assertEqual(len(runs("2026-09-19")[17]), 4)
        self.assertEqual(runs("2026-10-31")[13][0], ["07:10", "07:40"])
        self.assertEqual(runs("2026-11-01")[13][0], ["09:00", "09:20"])
        self.assertEqual(runs("2026-11-02")[13][-1], ["21:30", "22:00"])
        self.assertTrue(runs("2027-01-15"))
        self.assertFalse(runs("2027-01-16"))
        self.assertIn(
            "待公布", project(CALENDAR, date(2027, 1, 18))["message"]["message"]
        )

    def test_holiday_and_makeup_are_line_specific(self) -> None:
        for day in ("2026-09-25", "2026-10-01", "2026-10-07", "2027-01-01"):
            service = runs(day)
            self.assertEqual(len(service[7]), 4)
            self.assertNotIn(16, service)
            self.assertNotIn(17, service)
        for day in ("2026-09-20", "2026-10-10"):
            service = runs(day)
            self.assertEqual(len(service[7]), 8)
            self.assertEqual(len(service[16]), 4)
            self.assertEqual(service[13][0][0], "09:10")

    def test_exam_service_is_additive_and_expires(self) -> None:
        for day in ("2026-12-19", "2026-12-20"):
            service = runs(day)
            self.assertEqual(sum(len(service[r]) for r in (18, 19, 20, 21, 25, 26)), 10)
            self.assertEqual(service[19], [["18:00", None]])
            self.assertEqual(
                service[21], [["07:25", None], ["13:20", None], ["17:50", None]]
            )
            self.assertEqual(service[13][2], ["18:00", "18:20"])
            self.assertEqual(len(service[8]), 4)
        for day in ("2026-12-18", "2026-12-21", "2026-12-26", "2026-12-27"):
            self.assertNotIn(19, runs(day))
        projected = project(CALENDAR, date(2026, 12, 20))
        self.assertEqual(projected["slotDates"]["weekday"], "2026-12-21")
        self.assertIn(15, [s["id"] for s in projected["weekday_routes"]])
        self.assertNotIn(19, [s["id"] for s in projected["saturday_routes"]])

    def test_december_21_departures_match_both_official_tables(self) -> None:
        service = runs("2026-12-21")
        for route, expected in {
            7: "06:40 08:00 09:35 11:30 12:50 14:30 16:00 17:40 18:30 19:30 22:05",
            8: (
                "06:50 08:00 09:35 11:30 12:50 14:30 "
                "16:00 17:40 18:30 19:30 21:20 22:05"
            ),
            13: "07:10 08:50 10:00 12:30 13:20 15:00 16:00 17:45 18:30 21:30 22:30",
            14: "08:00 09:00 10:00 12:30 13:30 16:00 18:40 21:00 22:10 22:50",
        }.items():
            self.assertEqual([row[0] for row in service[route]], expected.split())
        self.assertEqual(
            service[15],
            [
                ["07:20", "07:25", "07:30", None, "08:10"],
                ["07:40", "07:45", "07:50", None, "08:30"],
            ],
        )
        self.assertNotIn(15, runs("2026-12-26"))
        self.assertEqual(service[13][2], ["10:00", "10:20"])
        self.assertEqual(service[13][-2], ["21:30", "21:50"])
        self.assertEqual(service[14][6], ["18:40", "19:10"])
        sources = CALENDAR["calendar"]["tables"]
        self.assertTrue(sources["campus-fall"]["estimatedArrival"])
        self.assertTrue(sources["exam"]["extra"])
        for schedule in CALENDAR["weekday_routes"]:
            if schedule["table"] == "taihu-dec":
                clock = "17:45" if schedule["route"]["id"] == 13 else "09:00"
                self.assertIn("科花西苑北门", schedule["via"][clock]["zh-cn"])
                self.assertEqual(len(schedule["added"]), 4)

    def test_rejects_ambiguous_or_malformed_service(self) -> None:
        table = TABLES[-1]
        for bad in (
            replace(table, key=TABLES[0].key),
            replace(table, start="2026-12-20"),
            replace(table, end="2026-12-01"),
            replace(table, added={7: ("05:00",)}),
            replace(table, weekday={7: ("25:00 25:10 - 25:30",)}),
            replace(table, weekday={7: ("07:00 07:15 - 06:00",)}),
            replace(table, weekday={7: ("07:00",)}),
            replace(table, weekday={7: ("08:00 08:05 - 08:50",) * 2}),
        ):
            with self.assertRaises(ValueError):
                calendar_payload((*TABLES[:-1], bad))


if __name__ == "__main__":
    unittest.main()
