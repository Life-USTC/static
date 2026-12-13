from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.request_import import read_json

PLATFORM_BUILDERS = {
    "catalog": (
        "catalog_curriculum",
        "course_catalog",
        "course_substitutions",
        "section_catalog",
        "catalog_groups",
        "study_plans",
    ),
    "jw": ("jw",),
    "young": ("young",),
    "blackboard": ("blackboard",),
}
BUILDER_NAMES = tuple(name for group in PLATFORM_BUILDERS.values() for name in group)
LAST_SUCCESS_PREFIX = "collector_last_success_"


def build_health(builders: dict[str, dict[str, str]]) -> str:
    return (
        "complete"
        if builders.keys() == set(BUILDER_NAMES)
        and all(
            isinstance(row, dict) and row.get("status") == "ok"
            for row in builders.values()
        )
        else "degraded"
    )


def collector_report(
    builders: dict[str, dict[str, str]], metadata: dict[str, str]
) -> dict[str, dict[str, str]]:
    """Pair each attempted collection with the last success in this SQLite copy."""
    generated = datetime.fromisoformat(metadata["generated_at"])
    if generated.tzinfo is None:
        raise ValueError("Snapshot generation time must include a timezone")
    report = {}
    for name in BUILDER_NAMES:
        row = builders.get(name)
        if not isinstance(row, dict):
            row = {}
        fresh = row.get("status") == "ok"
        result = {"status": "ok" if fresh else "failed"}
        error = row.get("error")
        if (
            not fresh
            and isinstance(error, str)
            and re.fullmatch(
                r"[A-Za-z][A-Za-z0-9_]{0,63}(?:Error|Exception|Timeout)", error
            )
        ):
            result["error"] = error
        value = (
            row.get("lastSuccessfulAt")
            if fresh
            else metadata.get(LAST_SUCCESS_PREFIX + name)
        )
        if isinstance(value, str):
            try:
                observed = datetime.fromisoformat(value)
                if observed.tzinfo and observed <= generated:
                    result["lastSuccessfulAt"] = observed.astimezone(UTC).isoformat()
            except (ValueError, OverflowError):
                pass  # Legacy or invalid cache times are unknown.
        report[name] = result
    return report


def incomplete_collectors(directory: Path, platform: str = "all") -> list[str]:
    """Require fresh success from each expected builder, never cached data."""
    platforms = (
        PLATFORM_BUILDERS
        if platform == "all"
        else {platform: PLATFORM_BUILDERS[platform]}
    )
    failures = []
    for name, expected in platforms.items():
        path = directory / f"collector-status-{name}" / "build-status.json"
        try:
            builders = json.loads(path.read_text(encoding="utf-8"))["builders"]
            if not isinstance(builders, dict) or set(builders) != set(expected):
                raise ValueError("unexpected builder set")
            for builder in expected:
                if (
                    not isinstance(builders[builder], dict)
                    or builders[builder].get("status") != "ok"
                ):
                    failures.append(builder)
        except (OSError, ValueError, KeyError, TypeError):
            failures.append(f"{name} (missing or invalid status)")
    return failures


def _published_time(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is not None:
                return stamp.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    return None


def _semester_count(data: dict, name: str) -> int:
    ids = data.get(name)
    if not isinstance(ids, list) or any(type(n) is not int or n <= 0 for n in ids):
        raise ValueError("Invalid semester scope")
    return len(ids)


def publication_summary(
    manifest: dict, status: dict, now: datetime, max_age_hours: int | None = None
) -> tuple[str, bool]:
    """Report only known collector names and validated fields from one publication."""
    snapshot = manifest.get("snapshot")
    digest = snapshot.get("sha256") if isinstance(snapshot, dict) else None
    generated = _published_time(manifest.get("generatedAt"))
    health = manifest.get("health")
    builders = status.get("builders")
    scope = manifest.get("sourceAvailability")
    if (
        type(manifest.get("manifestVersion")) is not int
        or manifest["manifestVersion"] != 1
        or not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
        or generated is None
        or generated > now
        or health not in ("complete", "degraded")
        or not isinstance(builders, dict)
        or not isinstance(scope, dict)
    ):
        raise ValueError("Invalid publication")
    if (
        digest != status.get("snapshotSha256")
        or manifest["generatedAt"] != status.get("generatedAt")
        or health != status.get("health")
    ):
        return "Published files disagree. Retry after the publication finishes.", False

    curriculum = _semester_count(scope, "unavailableCurriculumSemesterJwIds")
    exams = _semester_count(scope, "unavailableExamSemesterJwIds")
    retained = _semester_count(status, "retainedCurriculumSemesterJwIds")
    lines = [
        f"Snapshot {digest}",
        f"Unavailable semesters  curriculum {curriculum}  exams {exams}",
        f"Retained curriculum semesters  {retained}",
        f"{'Source':<23} {'Result':<9} {'UTC time':<21} Age",
    ]
    ok = health == "complete" and not (curriculum or exams)
    if set(builders) != set(BUILDER_NAMES):
        lines.append("Incomplete or unexpected collector inventory")
        ok = False

    for name in ("publication", *BUILDER_NAMES):
        if name == "publication":
            result, stamp = health, generated
        else:
            row = builders.get(name)
            if not isinstance(row, dict):
                row = {}
            result = row.get("status")
            if result not in ("ok", "failed"):
                result = "unknown"
            ok = ok and result == "ok"
            stamp = _published_time(row.get("lastSuccessfulAt"))
        if stamp is None or stamp > generated:
            timestamp, age = "unknown", "unknown"
            ok = False
        else:
            timestamp = stamp.strftime("%Y-%m-%d %H:%M:%S")
            seconds = (now - stamp).total_seconds()
            hours, minutes = divmod(int(seconds // 60), 60)
            age = f"{hours}h {minutes:02d}m"
            if max_age_hours is not None and seconds > max_age_hours * 3600:
                age += "  stale"
                ok = False
        lines.append(f"{name:<23} {result:<9} {timestamp:<21} {age}")
    return "\n".join(lines), ok


def check_publication(max_age_hours: int | None) -> None:
    base = "https://static.life-ustc.tiankaima.dev/"
    headers = {"Cache-Control": "no-cache", "Accept": "application/json"}
    try:
        manifest = read_json(Request(base + "snapshot-manifest.json", headers=headers))
        status = read_json(Request(base + "build-status.json", headers=headers))
        summary, ok = publication_summary(
            manifest, status, datetime.now(UTC), max_age_hours
        )
    except (OSError, HTTPException, ValueError, RecursionError):
        raise SystemExit("Could not read a valid published snapshot report") from None
    print(summary)
    if not ok:
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Check collector completeness and freshness"
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "directory", nargs="?", type=Path, help="Local collector status artifacts"
    )
    source.add_argument(
        "--published",
        action="store_true",
        help="Read the public manifest and collector report",
    )
    parser.add_argument(
        "--max-age-hours",
        type=int,
        help="Maximum age of the publication and every collector success",
    )
    parser.add_argument(
        "--platform", choices=("all", *PLATFORM_BUILDERS), default="all"
    )
    args = parser.parse_args()
    if args.max_age_hours is not None and (
        not args.published or args.max_age_hours <= 0
    ):
        parser.error("--max-age-hours requires --published and a positive integer")
    if args.published:
        if args.platform != "all":
            parser.error("--platform selects local collector artifacts only")
        check_publication(args.max_age_hours)
        return
    failures = incomplete_collectors(args.directory, args.platform)
    if failures:
        raise SystemExit("Incomplete collectors: " + ", ".join(failures))
    print("All requested collectors completed successfully")


if __name__ == "__main__":
    main()
