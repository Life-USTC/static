"""Observe the public snapshot receipt without requesting another import."""

import json
import os
import re
import time
from datetime import UTC, datetime
from http.client import HTTPException
from urllib.request import Request

from tools.request_import import read_json
from tools.snapshot_health import (
    _published_time,
    applied_snapshot_summary,
    publication_summary,
)

BASE = "https://github.com/Life-USTC/static/releases/latest/download/"
RECEIPT = "https://life-ustc.tiankaima.dev/api/catalog/snapshot"
WARN_SECONDS = 10 * 60
IMPORT_SECONDS = 30 * 60
MAX_AGE_HOURS = 36
POLL_SECONDS = 60
READ_ERRORS = (OSError, HTTPException, ValueError, RecursionError)


def fetch(url: str) -> dict:
    return read_json(
        Request(
            url,
            headers={
                "Cache-Control": "no-cache",
                "Accept": "application/json",
                "User-Agent": "Life-USTC-Snapshot-Health/1.0",
            },
        )
    )


def monitor(expected: dict | None = None) -> None:
    """Follow a specific deployment, or check the current publication independently."""
    started = time.monotonic()
    if expected is not None:
        digest = expected.get("sha256")
        generated = _published_time(expected.get("generatedAt"))
        if (
            not isinstance(digest, str)
            or not re.fullmatch("[a-f0-9]{64}", digest)
            or generated is None
        ):
            raise SystemExit("Invalid deployment identity")
        manifest = {
            "snapshot": {"sha256": digest},
            "generatedAt": expected["generatedAt"],
        }
        print(f"Expected snapshot {digest}")
    attempt = 0
    while True:
        attempt += 1
        report = ""
        healthy = matched = False
        grace = 0.0
        reason = "Snapshot metadata or Server receipt unavailable or invalid."
        try:
            if expected is None:
                manifest = fetch(BASE + "manifest.json")
                status = manifest
                if "builders" not in manifest:
                    status = fetch(BASE + "build-status.json")
                report, healthy = publication_summary(
                    manifest, status, datetime.now(UTC), MAX_AGE_HOURS
                )
                generated = _published_time(manifest["generatedAt"])
            else:
                healthy = True
            now = datetime.now(UTC)
            if generated is None or generated > now:
                raise ValueError("Invalid generation")
            age = (now - generated).total_seconds()
            if healthy:
                grace = IMPORT_SECONDS - age
            applied, matched = applied_snapshot_summary(manifest, fetch(RECEIPT))
            report += f"\n\n## Server receipt\n\n{applied}"
            reason = applied.splitlines()[0] if healthy else "Publication unhealthy."
        except READ_ERRORS:
            report += f"\n{reason}"
        elapsed = time.monotonic() - started
        if healthy and matched and generated is not None:
            print(report)
            print(f"Receipt confirmed after {elapsed:.0f}s of observation.")
            if expected is not None:
                latency = (datetime.now(UTC) - generated).total_seconds()
                print(f"Generation to confirmation: {latency:.0f}s")
                if latency > WARN_SECONDS:
                    print("::warning::Generation to confirmation exceeded 10 minutes.")
            return
        remaining = IMPORT_SECONDS - elapsed
        if expected is None and attempt >= 3:
            remaining = min(remaining, grace)
        if remaining <= 0:
            print(report)
            print(f"::error::{reason} Unhealthy after {elapsed:.0f}s of observation.")
            raise SystemExit(
                "Snapshot monitor failed. Check publication health and Bridge delivery."
            )
        print(
            f"Check {attempt} after {elapsed:.0f}s: {reason}",
            flush=True,
        )
        time.sleep(min(POLL_SECONDS, remaining))


if __name__ == "__main__":
    target = os.environ.get("STATIC_IMPORT_SNAPSHOT")
    monitor(json.loads(target) if target is not None else None)
