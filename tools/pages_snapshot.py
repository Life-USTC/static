"""Publish exact compressed SQLite and an older-client projection."""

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

from sqlalchemy import (
    Connection,
    MetaData,
    Table,
    delete,
    func,
    literal,
    select,
    true,
)

from src.sqlite_backend import begin_sqlite_transaction, sqlite_driver
from src.sqlite_store import SNAPSHOT_FILENAME
from tools.snapshot_health import build_health, collector_report
from tools.sqlite_file import (
    check_foreign_keys,
    check_snapshot_integrity,
    snapshot_connection,
    vacuum_snapshot,
)

FULL_SNAPSHOT_FILENAME = SNAPSHOT_FILENAME + ".gz"
MANIFEST_FILENAME = "snapshot-manifest.json"
PAGES_MAX_BYTES = 1_000_000_000
CATALOG = re.compile(
    r"catalog_teach_(?:course_(?:infos|search|substitute_pool_list|groups?|module_info)"
    r"|lesson_infos|program_(?:tree|info|courses)|public_(?:semester_list|lesson_list_for_teach))"
    r"(?:_|$)"
)
TERM_METADATA = re.compile(r"catalog_semester_details_[0-9]+$")
DIAGNOSTICS = (".*", "*.observed.schema.json", "contract-report.json")
# Bridge reads the exact gzip snapshot. These tables would duplicate Young
# payloads in the legacy SQLite file without serving existing legacy readers.
FULL_ONLY_YOUNG = {
    "young_event_payloads",
    "young_student_series_items",
    "young_student_title_history",
}


def _omitted_from_legacy(name: str | None) -> bool:
    return bool(
        name
        and (
            name in FULL_ONLY_YOUNG
            or name.startswith("jw_catalog_")
            or CATALOG.match(name)
        )
    )


def _legacy_metadata_excluded(name: str | None) -> bool:
    return _omitted_from_legacy(name) or bool(
        name
        and (
            name.startswith(("young_series_", "young_title_history_"))
            or TERM_METADATA.match(name)
        )
    )


def compact(db: Connection) -> None:
    schema = MetaData()
    schema.reflect(bind=db)
    removed = [
        table for table in schema.tables.values() if _omitted_from_legacy(table.name)
    ]
    retained = [table for table in schema.tables.values() if table not in removed]
    for table in retained:
        for foreign_key in table.foreign_keys:
            parent = foreign_key.column.table
            if parent in removed:
                raise ValueError(f"{table.name} references omitted table {parent.name}")
    schema.drop_all(db, tables=removed)
    driver = sqlite_driver(db)
    driver.create_function("omit_catalog", 1, _omitted_from_legacy)
    driver.create_function("omit_metadata", 1, _legacy_metadata_excluded)
    fetches = schema.tables["upstream_fetches"]
    db.execute(delete(fetches).where(func.omit_catalog(fetches.c.source)))
    for table in retained:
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
    metadata = schema.tables["metadata"]
    db.execute(delete(metadata).where(func.omit_metadata(metadata.c.key)))
    check_foreign_keys(db, "Incomplete legacy SQLite relationships")
    vacuum_snapshot(db)


def copy_snapshot(source: Path, snapshot: Path, publish: bool) -> None:
    archive = source / FULL_SNAPSHOT_FILENAME
    if not publish and archive.exists():
        with gzip.open(archive, "rb") as packed, snapshot.open("wb") as output:
            shutil.copyfileobj(packed, output)
        return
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


def _write_manifest(staged: Path, db: Connection, table: Table) -> None:
    metadata = dict(db.execute(select(table.c.key, table.c.value)).all())
    snapshot = staged / SNAPSHOT_FILENAME
    compressed = staged / FULL_SNAPSHOT_FILENAME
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
        "snapshot": {
            "sha256": snapshot_sha256,
            "size": snapshot.stat().st_size,
        },
        "compressedSnapshot": {
            "url": FULL_SNAPSHOT_FILENAME,
            "sha256": _sha256(compressed),
            "size": compressed.stat().st_size,
        },
    }
    (staged / MANIFEST_FILENAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def stage(source: Path, target: Path, *, publish: bool) -> None:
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
        snapshot = staged / SNAPSHOT_FILENAME
        copy_snapshot(source, snapshot, publish)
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
            if publish:
                _compress_snapshot(snapshot, staged / FULL_SNAPSHOT_FILENAME)
                _write_manifest(staged, db, metadata)
        if publish:
            with snapshot_connection(snapshot, foreign_keys=False) as db:
                compact(db)
            (staged / ".nojekyll").touch()
            total = sum(
                path.stat().st_size for path in staged.rglob("*") if path.is_file()
            )
            if total > PAGES_MAX_BYTES:
                raise ValueError(
                    f"Pages artifact above the site limit: {total:,} bytes"
                )
        staged.rename(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "restore"))
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    stage(args.source, args.target, publish=args.command == "prepare")
