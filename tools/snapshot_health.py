from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit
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
        # download-artifact extracts a single match directly into the target.
        if platform != "all" and not path.parent.exists():
            path = directory / "build-status.json"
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


def validate_build_status(path: Path) -> list[str]:
    """Return failed or missing builders from one assembled build-status file."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        builders = payload["builders"]
        if not isinstance(builders, dict):
            raise ValueError("builders is not an object")
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return ["build-status.json (missing or invalid status)"]
    return [
        name
        for name in BUILDER_NAMES
        if not isinstance(builders.get(name), dict)
        or builders[name].get("status") != "ok"
    ]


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


def _matching_publication(manifest: dict, status: dict) -> bool:
    snapshot = status.get("snapshot")
    snapshot_sha = (
        snapshot.get("sha256")
        if isinstance(snapshot, dict)
        else status.get("snapshotSha256")
    )
    return (
        manifest["snapshot"]["sha256"] == snapshot_sha
        and manifest["generatedAt"] == status.get("generatedAt")
        and manifest["health"] == status.get("health")
    )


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
    if not _matching_publication(manifest, status):
        return "Published files disagree. Retry after the publication finishes.", False

    curriculum = _semester_count(scope, "unavailableCurriculumSemesterJwIds")
    exams = _semester_count(scope, "unavailableExamSemesterJwIds")
    retained = _semester_count(status, "retainedCurriculumSemesterJwIds")
    lines = [
        "## Snapshot health",
        "",
        f"- Snapshot: `{digest}`",
        f"- Publication health: **{health}**",
        f"- Unavailable semesters: curriculum **{curriculum}**, exams **{exams}**",
        f"- Retained curriculum semesters: **{retained}**",
        "",
        "### Sources",
        "",
        "| Source | Result | Last success (UTC) | Age |",
        "| --- | --- | --- | --- |",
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
        lines.append(f"| {name} | {result} | {timestamp} | {age} |")
    return "\n".join(lines), ok


def applied_snapshot_summary(manifest: dict, receipt: dict) -> tuple[str, bool]:
    """Compare a Server receipt with an already validated publication."""
    snapshot = receipt.get("snapshot")
    if snapshot is None and "snapshot" in receipt:
        return "Server has no applied snapshot.", False
    if not isinstance(snapshot, dict) or "youngSyncedAt" not in snapshot:
        raise ValueError("Invalid applied snapshot receipt")
    digest = snapshot.get("sha256")
    generated = _published_time(snapshot.get("generatedAt"))
    young = _published_time(snapshot["youngSyncedAt"])
    published = _published_time(manifest["generatedAt"])
    if (
        not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
        or generated is None
        or published is None
        or (young is None and snapshot["youngSyncedAt"] is not None)
    ):
        raise ValueError("Invalid applied snapshot receipt")

    # Bridge truncates both UTC clocks to PostgreSQL timestamp(3).
    published = published.replace(microsecond=published.microsecond // 1000 * 1000)
    same_digest = digest == manifest["snapshot"]["sha256"]
    matches = same_digest and generated == published
    if matches:
        result = "Applied snapshot matches the publication."
    elif not same_digest and generated < published:
        result = "Server has an older applied snapshot."
    else:
        result = "Applied snapshot differs from the publication."
    generated_time = generated.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    young_time = (
        young.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        if young
        else "unknown"
    )
    return (
        f"{result}\n"
        f"Applied snapshot {digest}\n"
        f"Generated {generated_time}\n"
        f"Young last synced {young_time}",
        matches,
    )


def _applied_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme in ("http", "https")
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and not parsed.fragment
            and (parsed.port is None or parsed.port > 0)
            and not any(char.isspace() for char in value)
        ):
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(
        "expected an HTTP(S) URL without credentials or a fragment"
    )


def check_publication(
    max_age_hours: int | None, applied_url: str | None = None
) -> None:
    base = "https://github.com/Life-USTC/static/releases/latest/download/"
    headers = {"Cache-Control": "no-cache", "Accept": "application/json"}
    try:
        manifest = read_json(Request(base + "manifest.json", headers=headers))
        status = manifest
        if "builders" not in manifest:
            status = read_json(Request(base + "build-status.json", headers=headers))
        summary, ok = publication_summary(
            manifest, status, datetime.now(UTC), max_age_hours
        )
    except (OSError, HTTPException, ValueError, RecursionError):
        raise SystemExit("Could not read a valid published snapshot report") from None
    print(summary)
    if applied_url is not None and _matching_publication(manifest, status):
        try:
            receipt_headers = headers | {"User-Agent": "Life-USTC-Snapshot-Health/1.0"}
            receipt = read_json(Request(applied_url, headers=receipt_headers))
            applied, applied_ok = applied_snapshot_summary(manifest, receipt)
        except (OSError, HTTPException, ValueError, RecursionError):
            applied, applied_ok = "Applied snapshot receipt unavailable.", False
        print(applied)
        print("Cache confirmation needs a separate receipt.")
        ok = ok and applied_ok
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
    source.add_argument(
        "--build-status",
        type=Path,
        help="Validate one assembled build-status.json",
    )
    parser.add_argument(
        "--max-age-hours",
        type=int,
        help="Maximum age of the publication and every collector success",
    )
    parser.add_argument(
        "--applied-url",
        type=_applied_url,
        help="Compare the publication with Server's applied snapshot receipt",
    )
    parser.add_argument(
        "--platform", choices=("all", *PLATFORM_BUILDERS), default="all"
    )
    args = parser.parse_args()
    if args.max_age_hours is not None and (
        not args.published or args.max_age_hours <= 0
    ):
        parser.error("--max-age-hours requires --published and a positive integer")
    if args.applied_url is not None and not args.published:
        parser.error("--applied-url requires --published")
    if args.published:
        if args.platform != "all":
            parser.error("--platform selects local collector artifacts only")
        check_publication(args.max_age_hours, args.applied_url)
        return
    if args.build_status is not None:
        failures = validate_build_status(args.build_status)
    else:
        failures = incomplete_collectors(args.directory, args.platform)
    if failures:
        raise SystemExit("Incomplete collectors: " + ", ".join(failures))
    print("All requested collectors completed successfully")


if __name__ == "__main__":
    main()
