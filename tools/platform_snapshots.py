"""Assemble independent CD platform results without changing published schema."""

import argparse
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import (
    Column,
    Connection,
    Integer,
    MetaData,
    Table,
    delete,
    func,
    inspect,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.schema import BLANK_SCHEMA, CreateIndex, CreateTable

from src.sqlite_backend import sqlite_driver
from src.sqlite_store import SCHEMA_VERSION, SNAPSHOT_FILENAME
from tools.snapshot_health import build_health
from tools.sqlite_file import (
    attach_snapshot,
    check_foreign_keys,
    snapshot_connection,
)

PLATFORMS = ("academic", "jw", "young", "blackboard")


def owner(name: str) -> str:
    if name.startswith("jw_catalog_"):
        return "jw"
    return next(
        (
            platform
            for platform in ("young", "blackboard")
            if name.startswith(platform + "_")
        ),
        "academic",
    )


def _register_owner(db: Connection) -> None:
    sqlite_driver(db).create_function("snapshot_owner", 1, owner)


def _copy_rows(
    db: Connection, source: Table, target: Table, fetch_map: Table, platform: str
) -> None:
    columns = []
    for column in source.columns:
        is_fetch_id = column.name == "fetch_id" or (
            source.name == "upstream_fetches" and column.name == "id"
        )
        columns.append(
            select(fetch_map.c.new)
            .where(fetch_map.c.old == column)
            .correlate(source)
            .scalar_subquery()
            if is_fetch_id
            else column
        )
    records = select(*columns).select_from(source)
    if source.name == "upstream_fetches":
        records = records.where(func.snapshot_owner(source.c.source) == platform)
    elif source.name == "metadata":
        records = records.where(
            or_(
                func.snapshot_owner(source.c.key) == platform,
                source.c.key == "schema_version",
            )
        )
    db.execute(
        insert(target)
        .prefix_with("OR REPLACE", dialect="sqlite")
        .from_select([column.name for column in source.columns], records)
    )


def copy_platform(source: Path, target: Path, platform: str) -> None:
    with snapshot_connection(target, foreign_keys=False) as db, db.begin():
        attach_snapshot(db, source)
        _register_owner(db)
        source_schema = MetaData()
        names = [
            name
            for name in inspect(db).get_table_names(schema="incoming")
            if name in {"metadata", "upstream_fetches"} or owner(name) == platform
        ]
        source_schema.reflect(bind=db, schema="incoming", only=names)
        metadata = source_schema.tables["incoming.metadata"]
        version = db.scalar(
            select(metadata.c.value).where(metadata.c.key == "schema_version")
        )
        if version != str(SCHEMA_VERSION):
            raise ValueError("Incompatible platform snapshot schema")

        target_schema = MetaData()
        tables = [source_schema.tables[f"incoming.{name}"] for name in names]
        for table in tables:
            created = table.to_metadata(
                target_schema,
                schema=None,
                referred_schema_fn=lambda *_: BLANK_SCHEMA,
            )
            # The schema's synthetic row IDs use AUTOINCREMENT. SQLite reflection
            # does not recover that option from the original table.
            if created.name == "upstream_fetches" or list(
                created.primary_key.columns.keys()
            ) == ["store_id"]:
                created.dialect_options["sqlite"]["autoincrement"] = True
        for created in target_schema.tables.values():
            db.execute(CreateTable(created, if_not_exists=True))

        fetches = source_schema.tables["incoming.upstream_fetches"]
        target_fetches = target_schema.tables[fetches.name]
        offset = db.scalar(select(func.coalesce(func.max(target_fetches.c.id), 0)))
        fetch_map = Table(
            "fetch_map",
            MetaData(),
            Column("old", Integer, primary_key=True),
            Column("new", Integer, nullable=False),
            prefixes=["TEMPORARY"],
        )
        fetch_map.create(db)
        db.execute(
            insert(fetch_map).from_select(
                ["old", "new"],
                select(
                    fetches.c.id, offset + func.row_number().over(order_by=fetches.c.id)
                ).where(func.snapshot_owner(fetches.c.source) == platform),
            )
        )
        for table in tables:
            created = target_schema.tables[table.name]
            _copy_rows(db, table, created, fetch_map, platform)
            if owner(created.name) == platform:
                for index in created.indexes:
                    db.execute(CreateIndex(index, if_not_exists=True))


def extract(build: Path, output: Path, platform: str) -> None:
    output.mkdir(parents=True)
    snapshot = output / SNAPSHOT_FILENAME
    if platform == "academic":
        shutil.copyfile(build / SNAPSHOT_FILENAME, snapshot)
        for name in ("schemas", "life-ustc-static-guesses.sqlite"):
            source = build / name
            if source.is_dir():
                shutil.copytree(source, output / name)
            elif source.is_file():
                shutil.copyfile(source, output / name)
        diagnostics = Path(".artifacts/upstream-contracts")
        if diagnostics.is_dir():
            shutil.copytree(diagnostics, output / "diagnostics")
    else:
        copy_platform(build / SNAPSHOT_FILENAME, snapshot, platform)
    shutil.copyfile(build / "build-status.json", output / "build-status.json")


def merge(parts: Path, build: Path) -> None:
    build.mkdir(parents=True, exist_ok=True)
    academic = parts / "static-academic"
    snapshot = build / SNAPSHOT_FILENAME
    if snapshot.exists():
        raise ValueError("Assembly requires a fresh output directory")
    shutil.copyfile(academic / SNAPSHOT_FILENAME, snapshot)
    with snapshot_connection(snapshot, foreign_keys=False) as db, db.begin():
        schema = MetaData()
        schema.reflect(bind=db)
        schema.drop_all(
            db,
            tables=[
                table
                for table in schema.tables.values()
                if owner(table.name) != "academic"
            ],
        )
        _register_owner(db)
        fetches = schema.tables["upstream_fetches"]
        metadata = schema.tables["metadata"]
        db.execute(
            delete(fetches).where(func.snapshot_owner(fetches.c.source) != "academic")
        )
        db.execute(
            delete(metadata).where(func.snapshot_owner(metadata.c.key) != "academic")
        )
    builders = {}
    for platform in PLATFORMS:
        part = parts / f"static-{platform}"
        builders.update(
            json.loads((part / "build-status.json").read_text())["builders"]
        )
        if platform != "academic":
            copy_platform(part / SNAPSHOT_FILENAME, snapshot, platform)
    with snapshot_connection(snapshot) as db, db.begin():
        check_foreign_keys(db, "Merged platform snapshot has broken references")
        metadata = Table("metadata", MetaData(), autoload_with=db)
        db.execute(
            update(metadata)
            .where(metadata.c.key == "generated_at")
            .values(value=datetime.now(UTC).isoformat())
        )
    for name in ("schemas", "life-ustc-static-guesses.sqlite"):
        source = academic / name
        if source.is_dir():
            shutil.copytree(source, build / name, dirs_exist_ok=True)
        elif source.is_file():
            shutil.copyfile(source, build / name)
    if (academic / "diagnostics").is_dir():
        shutil.copytree(
            academic / "diagnostics",
            ".artifacts/upstream-contracts",
            dirs_exist_ok=True,
        )
    status = {"builders": builders, "health": build_health(builders)}
    (build / "build-status.json").write_text(json.dumps(status, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("extract", "merge"))
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--platform", choices=PLATFORMS)
    args = parser.parse_args()
    if args.command == "extract":
        if args.platform is None:
            parser.error("extract requires --platform")
        extract(args.source, args.target, args.platform)
    else:
        merge(args.source, args.target)
