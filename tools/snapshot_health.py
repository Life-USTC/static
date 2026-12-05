from __future__ import annotations

import argparse
import json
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


def build_health(builders: dict[str, dict[str, str]]) -> str:
    expected = {name for names in PLATFORM_BUILDERS.values() for name in names}
    return (
        "complete"
        if builders.keys() == expected
        and all(row.get("status") == "ok" for row in builders.values())
        else "degraded"
    )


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
