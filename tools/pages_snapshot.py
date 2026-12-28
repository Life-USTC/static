"""Publish one complete gzip snapshot and restore verified SQLite caches."""

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import Connection, MetaData, Table, literal, select, true

from src.sqlite_backend import begin_sqlite_transaction
from src.sqlite_store import SNAPSHOT_FILENAME
from tools.snapshot_health import build_health, collector_report
from tools.sqlite_file import (
    check_foreign_keys,
    check_snapshot_integrity,
    snapshot_connection,
)

FULL_SNAPSHOT_FILENAME = SNAPSHOT_FILENAME + ".gz"
MANIFEST_FILENAME = "snapshot-manifest.json"
RELEASE_SNAPSHOT_FILENAME = "data.sqlite.gz"
RELEASE_MANIFEST_FILENAME = "manifest.json"
MANIFEST_MAX_BYTES = 64 * 1024
PAGES_MAX_BYTES = 1_000_000_000
DIAGNOSTICS = (".*", "*.observed.schema.json", "contract-report.json")


def _check_references(db: Connection, fetches: Table) -> None:
    check_foreign_keys(db, "Broken foreign key in SQLite snapshot")
    # Many normalized tables store fetch_id without a declared foreign key.
    fetches.metadata.reflect(bind=db)
    for table in fetches.metadata.tables.values():
        if "fetch_id" not in table.c:
            continue
        missing = (
            select(literal(1))
            .select_from(table)
            .where(table.c.fetch_id.not_in(select(fetches.c.id)))
            .limit(1)
        )
        if db.execute(missing).first() is not None:
            raise ValueError(f"{table.name} contains a missing fetch reference")


def _artifact_identity(entry: object) -> tuple[int, str]:
    if isinstance(entry, dict):
        size, digest = entry.get("size"), entry.get("sha256")
        if (
            type(size) is int
            and size > 0
            and isinstance(digest, str)
            and re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            return size, digest
    raise ValueError("Invalid snapshot artifact identity")


def _restore_verified_snapshot(
    manifest_path: Path, archive: Path, snapshot: Path, archive_name: str
) -> dict[str, str]:
    with manifest_path.open("rb") as report:
        body = report.read(MANIFEST_MAX_BYTES + 1)
    if len(body) > MANIFEST_MAX_BYTES:
        raise ValueError("Snapshot manifest is too large")
    manifest = json.loads(body)
    if (
        not isinstance(manifest, dict)
        or type(manifest.get("manifestVersion")) is not int
        or manifest["manifestVersion"] != 1
    ):
        raise ValueError("Unsupported snapshot manifest")
    generation, schema = (
        manifest.get("generatedAt"),
        manifest.get("snapshotSchemaVersion"),
    )
    if (
        not isinstance(generation, str)
        or not generation
        or not isinstance(schema, str)
        or not schema
    ):
        raise ValueError("Invalid snapshot manifest metadata")
    compressed = manifest.get("compressedSnapshot")
    if not isinstance(compressed, dict) or compressed.get("url") != archive_name:
        raise ValueError("Unexpected snapshot archive name")
    compressed_size, compressed_digest = _artifact_identity(compressed)
    raw_size, raw_digest = _artifact_identity(manifest.get("snapshot"))

    if not archive.is_file():
        raise ValueError("Snapshot manifest requires the complete gzip archive")
    digest = hashlib.sha256()
    expanded = 0
    with archive.open("rb") as packed:
        if os.fstat(packed.fileno()).st_size != compressed_size:
            raise ValueError("Snapshot archive size differs from manifest")
        if hashlib.file_digest(packed, "sha256").hexdigest() != compressed_digest:
            raise ValueError("Snapshot archive checksum differs from manifest")
        packed.seek(0)
        with gzip.GzipFile(fileobj=packed) as reader, snapshot.open("wb") as output:
            # Read at most one byte beyond the declared size, including at EOF.
            while chunk := reader.read(min(1024 * 1024, raw_size + 1 - expanded)):
                expanded += len(chunk)
                if expanded > raw_size:
                    raise ValueError("Expanded SQLite size differs from manifest")
                digest.update(chunk)
                output.write(chunk)
    if expanded != raw_size:
        raise ValueError("Expanded SQLite size differs from manifest")
    if digest.hexdigest() != raw_digest:
        raise ValueError("Expanded SQLite checksum differs from manifest")
    return {"generated_at": generation, "schema_version": schema}


def copy_snapshot(source: Path, snapshot: Path, publish: bool) -> dict[str, str] | None:
    archive = source / FULL_SNAPSHOT_FILENAME
    if not publish:
        manifest = source / MANIFEST_FILENAME
        if manifest.exists():
            return _restore_verified_snapshot(
                manifest, archive, snapshot, FULL_SNAPSHOT_FILENAME
            )
        # Some older Pages builds shipped gzip before manifests were introduced.
        if archive.exists():
            with gzip.open(archive, "rb") as packed, snapshot.open("wb") as output:
                shutil.copyfileobj(packed, output)
            return None
    raw = source / SNAPSHOT_FILENAME
    # Pin the rollback-journal database while copying its exact bytes.
    with snapshot_connection(raw, read_only=True) as db:
        begin_sqlite_transaction(db)
        metadata = Table("metadata", MetaData(), autoload_with=db)
        db.execute(select(metadata.c.key).limit(1)).first()
        if any(
            raw.with_name(raw.name + suffix).exists()
            for suffix in ("-wal", "-shm", "-journal")
        ):
            raise ValueError("Close SQLite writers before packaging")
        shutil.copyfile(raw, snapshot)
    return None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _compress_snapshot(snapshot: Path, destination: Path) -> None:
    pigz = shutil.which("pigz")
    workers = min(4, os.process_cpu_count() or 1)
    with snapshot.open("rb") as raw, destination.open("wb") as output:
        if pigz and workers > 1:
            subprocess.run(
                [pigz, "-9", "-n", "-p", str(workers), "-c"],
                stdin=raw,
                stdout=output,
                check=True,
            )
            return
        with gzip.GzipFile(filename="", fileobj=output, mode="wb", mtime=0) as archive:
            shutil.copyfileobj(raw, archive)


def _semester_ids(metadata: dict[str, str], key: str) -> list[int]:
    return [int(value) for value in metadata.get(key, "").split(",") if value]


def _write_manifest(
    staged: Path,
    snapshot: Path,
    db: Connection,
    table: Table,
    *,
    archive_name: str = FULL_SNAPSHOT_FILENAME,
    manifest_name: str = MANIFEST_FILENAME,
) -> None:
    metadata = dict(db.execute(select(table.c.key, table.c.value)).all())
    compressed = staged / archive_name
    status_path = staged / "build-status.json"
    assembled = json.loads(status_path.read_text(encoding="utf-8"))
    if (
        assembled.get("generatedAt", metadata["generated_at"])
        != metadata["generated_at"]
    ):
        raise ValueError("Build status belongs to another snapshot generation")
    builders = assembled["builders"]
    health = build_health(builders)
    snapshot_sha256 = _sha256(snapshot)
    status = {
        "generatedAt": metadata["generated_at"],
        "snapshotSha256": snapshot_sha256,
        "health": health,
        "retainedCurriculumSemesterJwIds": _semester_ids(
            metadata, "curriculum_retained_semester_ids"
        ),
        "builders": {
            name: {"lastSuccessfulAt": None, **row}
            for name, row in collector_report(builders, metadata).items()
        },
    }
    status_path.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
    manifest = {
        "manifestVersion": 1,
        "snapshotSchemaVersion": metadata["schema_version"],
        "generatedAt": metadata["generated_at"],
        "health": health,
        "sourceAvailability": {
            "unavailableCurriculumSemesterJwIds": _semester_ids(
                metadata, "curriculum_unavailable_semester_ids"
            ),
            "unavailableExamSemesterJwIds": _semester_ids(
                metadata, "catalog_exam_unavailable_semester_ids"
            ),
        },
        "retainedCurriculumSemesterJwIds": status["retainedCurriculumSemesterJwIds"],
        "builders": status["builders"],
        "snapshot": {
            "sha256": snapshot_sha256,
            "size": snapshot.stat().st_size,
        },
        "compressedSnapshot": {
            "url": archive_name,
            "sha256": _sha256(compressed),
            "size": compressed.stat().st_size,
        },
    }
    (staged / manifest_name).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def prepare_release(source: Path, target: Path) -> None:
    """Prepare only the two files uploaded to a GitHub Release."""
    source, target = source.resolve(), target.resolve()
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise ValueError("Source and destination must be separate directories")
    with TemporaryDirectory(dir=target.parent) as scratch:
        staged = Path(scratch) / "release"
        staged.mkdir()
        shutil.copyfile(source / "build-status.json", staged / "build-status.json")
        snapshot = Path(scratch) / SNAPSHOT_FILENAME
        copy_snapshot(source, snapshot, True)
        with snapshot_connection(snapshot, read_only=True) as db:
            check_snapshot_integrity(db)
            schema = MetaData()
            metadata = Table("metadata", schema, autoload_with=db)
            fetches = Table("upstream_fetches", schema, autoload_with=db)
            db.execute(
                select(metadata.c.key, fetches.c.id)
                .select_from(metadata.join(fetches, true()))
                .limit(1)
            ).first()
            _check_references(db, fetches)
            archive = staged / RELEASE_SNAPSHOT_FILENAME
            _compress_snapshot(snapshot, archive)
            _write_manifest(
                staged,
                snapshot,
                db,
                metadata,
                archive_name=RELEASE_SNAPSHOT_FILENAME,
                manifest_name=RELEASE_MANIFEST_FILENAME,
            )
        (staged / "build-status.json").unlink()
        staged.rename(target)


def restore_release(source: Path, target: Path) -> dict[str, str]:
    """Restore a verified GitHub Release into the raw snapshot path."""
    source, target = source.resolve(), target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    try:
        result = _restore_verified_snapshot(
            source / RELEASE_MANIFEST_FILENAME,
            source / RELEASE_SNAPSHOT_FILENAME,
            temporary,
            RELEASE_SNAPSHOT_FILENAME,
        )
        temporary.replace(target)
        return result
    finally:
        temporary.unlink(missing_ok=True)


def stage(source: Path, target: Path, *, publish: bool) -> int | None:
    """Atomically prepare a site or restore a cache. Return the published byte count."""
    total = None
    source, target = source.resolve(), target.resolve()
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise ValueError("Source and destination must be separate directories")
    with TemporaryDirectory(dir=target.parent) as scratch:
        staged = Path(scratch) / "artifact"
        ignore = [
            "rss",
            SNAPSHOT_FILENAME,
            FULL_SNAPSHOT_FILENAME,
            SNAPSHOT_FILENAME + "-*",
        ]
        if publish:
            ignore.extend(DIAGNOSTICS)
        shutil.copytree(source, staged, ignore=shutil.ignore_patterns(*ignore))
        # Only a restored collector cache needs the raw database in its output.
        snapshot = (Path(scratch) if publish else staged) / SNAPSHOT_FILENAME
        expected_metadata = copy_snapshot(source, snapshot, publish)
        with snapshot_connection(snapshot, read_only=True) as db:
            check_snapshot_integrity(db)
            schema = MetaData()
            metadata = Table("metadata", schema, autoload_with=db)
            fetches = Table("upstream_fetches", schema, autoload_with=db)
            db.execute(
                select(metadata.c.key, fetches.c.id)
                .select_from(metadata.join(fetches, true()))
                .limit(1)
            ).first()
            if expected_metadata is not None:
                restored_metadata = dict(
                    db.execute(
                        select(metadata.c.key, metadata.c.value).where(
                            metadata.c.key.in_(expected_metadata)
                        )
                    ).all()
                )
                if restored_metadata != expected_metadata:
                    raise ValueError("Restored SQLite metadata differs from manifest")
            if publish:
                _check_references(db, fetches)
                _compress_snapshot(snapshot, staged / FULL_SNAPSHOT_FILENAME)
                _write_manifest(staged, snapshot, db, metadata)
        if publish:
            (staged / ".nojekyll").touch()
            total = sum(
                path.stat().st_size for path in staged.rglob("*") if path.is_file()
            )
            if total > PAGES_MAX_BYTES:
                raise ValueError(
                    f"Pages artifact above the site limit: {total:,} bytes "
                    f"({total - PAGES_MAX_BYTES:,} bytes over budget)"
                )
        staged.rename(target)
    return total


def report_pages_usage(size: int, summary: Path | None = None) -> None:
    message = (
        f"Pages uses {size:,} of {PAGES_MAX_BYTES:,} bytes "
        f"({PAGES_MAX_BYTES - size:,} bytes remaining)."
    )
    print(f"::warning::{message}" if size * 10 >= PAGES_MAX_BYTES * 9 else message)
    if summary is not None:
        with summary.open("a", encoding="utf-8") as output:
            output.write(f"## Pages size\n\n{message}\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=("prepare", "restore", "prepare-release", "restore-release")
    )
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    if args.command == "prepare-release":
        prepare_release(args.source, args.target)
        raise SystemExit(0)
    if args.command == "restore-release":
        restore_release(args.source, args.target)
        raise SystemExit(0)
    size = stage(args.source, args.target, publish=args.command == "prepare")
    if size is not None:
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        report_pages_usage(size, Path(summary) if summary else None)
