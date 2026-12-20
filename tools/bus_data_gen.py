"""Build the reviewed operating calendar and a v3 projection for older readers."""

import argparse
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from tools.bus_timetables import (
    ADJUSTMENT,
    CALENDAR,
    OFFICIAL,
    ROUTES,
    STOPS,
    TABLES,
    TERM_END,
    Label,
    Table,
)

STATIC = Path(__file__).resolve().parent.parent / "static"
RELEASE = "hefei-2026-12-21"
REFERENCE = date(2026, 12, 21)
DAYS = ("weekday", "saturday", "sunday")
SEASONS = (
    ("2026-08-01", "2026-08-29", "summer"),
    ("2026-08-30", TERM_END, "term"),
)
FALL_NOTICE = OFFICIAL + "1364/25670.htm"
EXCEPTIONS = (
    ("2026-09-20", "2026-09-20", "makeup", FALL_NOTICE),
    ("2026-09-25", "2026-09-27", "holiday", FALL_NOTICE),
    ("2026-10-01", "2026-10-07", "holiday", FALL_NOTICE),
    ("2026-10-10", "2026-10-10", "makeup", FALL_NOTICE),
    ("2027-01-01", "2027-01-03", "holiday", CALENDAR),
)


def localized(label: Label) -> dict[str, str]:
    return {"zh-cn": label[0], "en-us": label[1]}


def daily_plan(day: str, tables: tuple[Table, ...]) -> dict:
    season = next(name for start, end, name in SEASONS if start <= day <= end)
    kind, url = next(
        ((kind, url) for start, end, kind, url in EXCEPTIONS if start <= day <= end),
        ("regular", CALENDAR),
    )
    selected = {}
    for table in tables:
        if not table.start <= day <= table.end:
            continue
        selected[table.key] = {
            "makeup": "weekday",
            "holiday": table.holiday,
            "regular": "auto",
        }[kind]
    return {"season": season, "kind": kind, "sourceUrl": url, "services": selected}


def windows(tables: tuple[Table, ...]) -> list[dict]:
    """Coalesce only adjacent dates with identical service rules."""
    result = []
    for start, end, _ in SEASONS:
        current = date.fromisoformat(start)
        previous = None
        while current <= date.fromisoformat(end):
            day = current.isoformat()
            plan = daily_plan(day, tables)
            if previous == plan:
                result[-1]["until"] = day
            else:
                result.append({"from": day, "until": day, **plan})
            previous = plan
            current += timedelta(days=1)
    return result


def calendar_payload(tables: tuple[Table, ...] = TABLES) -> dict:
    """Each schedule belongs to a source, even when two sources use one route."""
    campuses = {
        key: dict(id=key, name=name, latitude=lat, longitude=lon)
        for key, (name, lat, lon) in STOPS.items()
    }
    routes = {
        key: {"id": key, "campuses": [campuses[stop] for stop in stops]}
        for key, stops in ROUTES.items()
    }
    schedules: dict[str, list[dict]] = {day + "_routes": [] for day in DAYS}
    sources = {}
    for table in tables:
        if table.key in sources or date.fromisoformat(table.start) > date.fromisoformat(
            table.end
        ):
            raise ValueError(f"Invalid period {table.key}")
        sources[table.key] = {
            "title": localized(table.title),
            "from": table.start,
            "until": table.end,
            "url": table.url,
            "extra": table.extra,
            "estimatedArrival": table.estimated_arrival,
            **({"boarding": localized(table.boarding)} if table.boarding else {}),
        }
        for day in DAYS:
            for route, rows in getattr(table, day).items():
                times = [[None if t == "-" else t for t in row.split()] for row in rows]
                starts = [row[0] if row and row[0] else "" for row in times]
                if len(starts) != len(set(starts)) or starts != sorted(starts):
                    raise ValueError(f"Unordered or duplicate trip {table.key}/{route}")
                for row in times:
                    clocks = [clock for clock in row if clock is not None]
                    if (
                        len(row) != len(ROUTES[route])
                        or not row[0]
                        or clocks != sorted(clocks)
                    ):
                        raise ValueError(f"Invalid stop count or missing start {row}")
                    for clock in clocks:
                        if datetime.strptime(clock, "%H:%M").strftime("%H:%M") != clock:
                            raise ValueError(f"Invalid time {clock}")
                data = schedules[day + "_routes"]
                schedule = {
                    "id": len(data) + 1,
                    "route": routes[route],
                    "table": table.key,
                    "time": times,
                }
                if day == "weekday":
                    added = table.added.get(route, ())
                    via = {
                        t: localized(note)
                        for (r, t), note in table.via.items()
                        if r == route
                    }
                    if not set(added).union(via).issubset(starts):
                        raise ValueError(
                            f"Unknown marked departure {table.key}/{route}"
                        )
                    if added:
                        schedule["added"] = list(added)
                    if via:
                        schedule["via"] = via
                data.append(schedule)

    periods = windows(tables)
    for period in periods:
        selected = period["services"]
        for day in DAYS:
            covered: set[int] = set()
            for key in selected:
                for schedule in schedules[day + "_routes"]:
                    if schedule["table"] != key:
                        continue
                    route = schedule["route"]["id"]
                    if route in covered:
                        raise ValueError(f"Overlapping timetables for route {route}")
                    covered.add(route)
    return {
        "campuses": list(campuses.values()),
        "routes": list(routes.values()),
        **schedules,
        "calendar": {
            "schema": 1,
            "key": RELEASE,
            "tables": sources,
            "windows": periods,
        },
        "message": {
            "message": "合肥校区班车运行日历（含暑假、秋季学期和临时调整）",
            "url": ADJUSTMENT,
        },
    }


def project(payload: dict, service_date: date) -> dict:
    """Fill each legacy slot for its next occurrence, counting today.

    This also gives Sunday night readers the new Monday service before
    the next Pages build. Dated consumers must use the full calendar.
    """
    day = service_date.isoformat()
    slot_dates: dict[str, str] = {}
    for offset in range(7):
        candidate = service_date + timedelta(days=offset)
        slot_dates.setdefault(
            DAYS[max(0, candidate.weekday() - 4)], candidate.isoformat()
        )
    result = {}
    today = {}
    for civil_day, slot in slot_dates.items():
        services = next(
            (
                w["services"]
                for w in payload["calendar"]["windows"]
                if w["from"] <= slot <= w["until"]
            ),
            {},
        )
        if slot == day:
            today = services
        schedules = []
        for table, override in services.items():
            if override == "off":
                continue
            pattern = civil_day if override == "auto" else override
            for schedule in payload[pattern + "_routes"]:
                if schedule["table"] == table:
                    route = schedule["route"]
                    schedules.append(
                        {"id": route["id"], "route": route, "time": schedule["time"]}
                    )
        result[civil_day + "_routes"] = sorted(schedules, key=lambda s: s["id"])
    ids = {s["id"] for rows in result.values() for s in rows}
    routes = [r for r in payload["routes"] if r["id"] in ids]
    stops = {stop["id"] for r in routes for stop in r["campuses"]}
    return {
        "campuses": [c for c in payload["campuses"] if c["id"] in stops],
        "routes": routes,
        **result,
        "serviceDate": day,
        "slotDates": slot_dates,
        "message": {
            "message": f"{day} 合肥校区班车" if today else f"{day} 班车安排待公布",
            "url": OFFICIAL + "1364/26279.htm"
            if "exam" in today
            else ADJUSTMENT
            if "gaoxin-dec" in today
            else "https://www.ustc.edu.cn/ggfw/rdlj.htm",
        },
    }


def write_json(path: Path, value: dict) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )


def generate_bus_data(
    output_path: Path | None = None, service_date: date = REFERENCE
) -> Path:
    target = output_path or STATIC / "bus_data_v3.json"
    payload = calendar_payload()
    write_json(target.with_name("bus_calendar_v1.json"), payload)
    write_json(target, project(payload, service_date))
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish-dir", type=Path)
    args = parser.parse_args()
    if args.publish_dir:
        generate_bus_data(
            args.publish_dir / "bus_data_v3.json",
            datetime.now(ZoneInfo("Asia/Shanghai")).date(),
        )
    else:
        generate_bus_data()
