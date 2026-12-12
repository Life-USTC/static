from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, datetime
from pathlib import Path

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


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify fresh collector completeness")
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--platform", choices=("all", *PLATFORM_BUILDERS), default="all"
    )
    args = parser.parse_args()
    failures = incomplete_collectors(args.directory, args.platform)
    if failures:
        raise SystemExit("Incomplete collectors: " + ", ".join(failures))
    print("All requested collectors completed successfully")


if __name__ == "__main__":
    main()
