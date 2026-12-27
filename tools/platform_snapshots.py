"""Stage independent collector results and assemble the published snapshot."""

import argparse
import gzip
import json
import shutil
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, TypeAdapter
from sqlalchemy import (
    Float,
    MetaData,
    Numeric,
    Table,
    delete,
    func,
    insert,
    or_,
    select,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.curriculum import finalize_curriculum, read_metadata, semester_fetches
from src.guesses import SQLiteGuessStore
from src.platforms.bb import (
    CONTENTS_SOURCE,
    PAGES_SOURCE,
    RESOURCES_SOURCE,
    BlackboardResult,
    apply_blackboard,
    load_previous_resources,
)
from src.platforms.young import (
    YOUNG_ACTIVE_SOURCE,
    YOUNG_ENDED_SOURCE,
    YoungResult,
    apply_young,
)
from src.sqlite_backend import begin_sqlite_transaction
from src.sqlite_store import (
    GUESSES_FILENAME,
    SCHEMA_VERSION,
    SNAPSHOT_FILENAME,
    SQLiteModelStore,
    SQLiteNumeric,
)
from src.upstream_contracts import (
    CATALOG_EXAMS,
    CATALOG_LESSONS,
    CATALOG_SEMESTERS,
    JW_SCHEDULES,
)
from tools.snapshot_health import (
    LAST_SUCCESS_PREFIX,
    PLATFORM_BUILDERS,
    build_health,
    collector_report,
)
from tools.sqlite_file import check_foreign_keys, snapshot_connection, vacuum_snapshot
from tools.upstream_schemas import export_upstream_schemas

PLATFORMS = tuple(PLATFORM_BUILDERS)
PREVIOUS_RUN = "previous-run-id"
RESULTS = {"young": YoungResult, "blackboard": BlackboardResult}
REQUIRED_TABLES = {
    "jw": (JW_SCHEDULES,),
    "young": (YOUNG_ACTIVE_SOURCE, YOUNG_ENDED_SOURCE),
    "blackboard": (CONTENTS_SOURCE, PAGES_SOURCE, RESOURCES_SOURCE),
}
BLACKBOARD_CACHE = "blackboard-cache.json"
JW_CACHE_READY = "jw-cache-ready"


def _result_path(directory: Path, platform: str) -> Path:
    return directory / f"{platform}.json.gz"


def write_result(directory: Path, platform: str, result: BaseModel) -> None:
    target = _result_path(directory, platform)
    temporary = target.with_suffix(".tmp")
    try:
        with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=3) as archive:
            archive.write(result.model_dump_json())
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def _read_status(directory: Path) -> dict[str, dict[str, str]]:
    payload = json.loads((directory / "build-status.json").read_text(encoding="utf-8"))
    return TypeAdapter(dict[str, dict[str, str]]).validate_python(payload["builders"])


def _is_jw(name: str) -> bool:
    return name.startswith("jw_")


def _keep_jw(path: Path) -> None:
    with snapshot_connection(path, foreign_keys=False) as db:
        schema = MetaData()
        schema.reflect(bind=db)
        tables = [
            table
            for name, table in schema.tables.items()
            if name not in {"metadata", "upstream_fetches"} and not _is_jw(name)
        ]
        begin_sqlite_transaction(db)
        schema.drop_all(db, tables=tables)
        fetches = schema.tables["upstream_fetches"]
        metadata = schema.tables["metadata"]
        db.execute(
            delete(fetches).where(~fetches.c.source.startswith("jw_", autoescape=True))
        )
        db.execute(
            delete(metadata).where(
                ~metadata.c.key.startswith("jw_", autoescape=True),
                metadata.c.key != "schema_version",
            )
        )
        check_foreign_keys(db, "JW staging has broken references")
        if tables:
            vacuum_snapshot(db)
        else:
            db.commit()


def extract(build: Path, output: Path, platform: str) -> None:
    output.mkdir(parents=True)
    if platform in RESULTS:
        staged = _result_path(build, platform)
        if staged.is_file():
            shutil.copyfile(staged, output / staged.name)
    elif platform == "catalog" or _read_status(build)["jw"]["status"] == "ok":
        source = build / SNAPSHOT_FILENAME
        if source.is_file():
            target = output / SNAPSHOT_FILENAME
            shutil.copyfile(source, target)
            if platform == "jw":
                _keep_jw(target)
        if platform == "catalog" and (build / PREVIOUS_RUN).is_file():
            shutil.copyfile(build / PREVIOUS_RUN, output / PREVIOUS_RUN)
    shutil.copyfile(build / "build-status.json", output / "build-status.json")


def _reflect_school(db) -> MetaData:
    schema = MetaData()
    schema.reflect(
        bind=db,
        only=lambda name, _: name in {"metadata", "upstream_fetches"} or _is_jw(name),
    )
    for table in schema.tables.values():
        for column in table.c:
            if isinstance(column.type, Numeric) and not isinstance(column.type, Float):
                column.type = SQLiteNumeric()
    return schema


def _copy_rows(
    source: Session,
    writer: Session,
    table: Table,
    target: Table,
    fetch_ids: dict[int, int],
    *,
    updated: set[int] | None = None,
) -> None:
    records = select(table)
    if "fetch_id" in table.c and updated is not None:
        if not updated:
            return
        records = records.where(table.c.fetch_id.in_(updated))
    statement = insert(target)
    if table.name in {"jw_catalog_course_infos", "jw_room_types"}:
        course = sqlite_insert(target)
        statement = course.on_conflict_do_update(
            index_elements=list(target.primary_key.columns),
            set_={
                col.name: course.excluded[col.name]
                for col in target.c
                if not col.primary_key
            },
        )
    result = source.execute(records)
    columns = result.keys()
    for batch in result.partitions(1_000):
        rows = [dict(zip(columns, row, strict=True)) for row in batch]
        if "fetch_id" in table.c:
            for row in rows:
                row["fetch_id"] = fetch_ids[row["fetch_id"]]
        writer.execute(statement, rows)


def _copy_receipts(
    source: Session,
    writer: Session,
    incoming: Table,
    fetches: Table,
) -> tuple[dict[int, int], set[int], set[int]]:
    keys = [col.name for col in incoming.c if col.name != "id"]
    existing = {
        tuple(row[key] for key in keys): row["id"]
        for row in writer.execute(
            select(fetches).where(fetches.c.source.startswith("jw_", autoescape=True))
        ).mappings()
    }
    offset = writer.scalar(select(func.max(fetches.c.id))) or 0
    receipts = []
    fetch_ids = {}
    updated = set()
    for row in source.execute(select(incoming).order_by(incoming.c.id)).mappings():
        if not _is_jw(row["source"]):
            raise ValueError("JW staging contains an unrelated source")
        fetch_id = existing.pop(tuple(row[key] for key in keys), None)
        if fetch_id is None:
            fetch_id = offset + len(receipts) + 1
            receipts.append(dict(row) | {"id": fetch_id})
            updated.add(row["id"])
        fetch_ids[row["id"]] = fetch_id
    if receipts:
        writer.execute(insert(fetches), receipts)
    return fetch_ids, updated, set(existing.values())


def _create_jw_tables(
    incoming: MetaData, outgoing: MetaData, writer: Session, *, full: bool
) -> None:
    existing = [table for name, table in outgoing.tables.items() if _is_jw(name)]
    if full:
        outgoing.drop_all(writer.connection(), tables=existing)
        for table in existing:
            outgoing.remove(table)

    for table in incoming.sorted_tables:
        if not _is_jw(table.name) or table.name in outgoing.tables:
            continue
        copied = table.to_metadata(outgoing)
        if list(copied.primary_key.columns.keys()) == ["store_id"]:
            copied.dialect_options["sqlite"]["autoincrement"] = True
        copied.create(writer.connection())


def _import_jw(path: Path, target: Path, *, full: bool = False) -> None:
    with (
        snapshot_connection(path, read_only=True) as incoming,
        snapshot_connection(target, foreign_keys=False) as outgoing,
        Session(bind=incoming) as source,
        Session(bind=outgoing) as writer,
        writer.begin(),
    ):
        begin_sqlite_transaction(writer.connection())
        source_schema = _reflect_school(incoming)
        source_metadata = source_schema.tables["metadata"]
        version = source.scalar(
            select(source_metadata.c.value).where(
                source_metadata.c.key == "schema_version"
            )
        )
        if version != str(SCHEMA_VERSION):
            raise ValueError("Incompatible JW snapshot schema")

        target_schema = _reflect_school(outgoing)
        fetches = target_schema.tables["upstream_fetches"]
        metadata = target_schema.tables["metadata"]
        source_names = {name for name in source_schema.tables if _is_jw(name)}
        target_names = {name for name in target_schema.tables if _is_jw(name)}
        recreate = (
            full
            or source_names != target_names
            or any(
                set(source_schema.tables[name].c.keys())
                != set(target_schema.tables[name].c.keys())
                for name in source_names & target_names
            )
        )
        _create_jw_tables(source_schema, target_schema, writer, full=recreate)
        fetch_ids, updated, removed = _copy_receipts(
            source, writer, source_schema.tables["upstream_fetches"], fetches
        )
        for table in source_schema.sorted_tables:
            if not _is_jw(table.name):
                continue
            copied = target_schema.tables[table.name]
            if removed and not recreate:
                writer.execute(delete(copied).where(copied.c.fetch_id.in_(removed)))
            _copy_rows(
                source,
                writer,
                table,
                copied,
                fetch_ids,
                updated=None if recreate else updated,
            )
        if removed:
            writer.execute(delete(fetches).where(fetches.c.id.in_(removed)))
        writer.execute(
            delete(metadata).where(metadata.c.key.startswith("jw_", autoescape=True))
        )
        values = [
            dict(row)
            for row in source.execute(select(source_metadata)).mappings()
            if _is_jw(row["key"])
        ]
        if values:
            writer.execute(insert(metadata), values)
        check_foreign_keys(outgoing, "Assembled JW data has broken references")


def _apply_result(
    store: SQLiteModelStore,
    part: Path,
    platform: str,
    builders: dict[str, dict[str, str]],
) -> None:
    if builders[platform]["status"] != "ok":
        return
    with gzip.open(_result_path(part, platform), "rb") as archive:
        payload = archive.read()
    if platform == "young":
        apply_young(store, YoungResult.model_validate_json(payload))
    else:
        apply_blackboard(store, BlackboardResult.model_validate_json(payload))


class PreviousCurriculumRequiredError(ValueError):
    """The current source results disagree on a previously published semester."""


def _restore_scope(
    store: SQLiteModelStore,
    source: Session,
    schema: MetaData,
    root: str,
    terms: set[str],
) -> None:
    old_fetches = schema.tables["upstream_fetches"]
    receipts = source.execute(
        select(old_fetches)
        .where(
            old_fetches.c.source == root,
            old_fetches.c.ok == 1,
            or_(
                *(old_fetches.c.context == f"semester_id={term}" for term in terms),
                *(
                    old_fetches.c.context.endswith(f"&semester_id={term}")
                    for term in terms
                ),
            ),
        )
        .order_by(old_fetches.c.id)
    ).mappings()
    existing = semester_fetches(store, root)
    store.delete_fetches(
        [receipt.id for term in terms for receipt in existing.get(term, ())]
    )
    target_fetches = store.table("upstream_fetches")
    offset = store.session.scalar(select(func.max(target_fetches.c.id))) or 0
    ids = {}
    rows = []
    for row in receipts:
        ids[row["id"]] = offset + len(rows) + 1
        rows.append(dict(row) | {"id": ids[row["id"]]})
    if not rows:
        return
    store.session.execute(insert(target_fetches), rows)

    names = sorted(
        (name for name in schema.tables if name == root or name.startswith(root + "_")),
        key=len,
    )
    offsets: dict[str, int] = {}
    for name in names:
        source_table = schema.tables[name]
        target = store.table(name)
        offsets[name] = store.session.scalar(select(func.max(target.c.store_id))) or 0
        parent = max(
            (candidate for candidate in offsets if name.startswith(candidate + "_")),
            key=len,
            default=None,
        )
        records = source.execute(
            select(source_table).where(source_table.c.fetch_id.in_(ids))
        ).mappings()
        for batch in records.partitions(1_000):
            payload = []
            for row in batch:
                values = dict(row)
                values["store_id"] += offsets[name]
                values["fetch_id"] = ids[values["fetch_id"]]
                if parent is not None:
                    values["parent_store_id"] += offsets[parent]
                payload.append(values)
            store.session.execute(insert(target), payload)


def _source_schema(db, roots: tuple[str, ...]) -> MetaData:
    schema = MetaData()
    schema.reflect(
        bind=db,
        only=lambda name, _: (
            name in {"upstream_fetches", "metadata"}
            or any(name == root or name.startswith(root + "_") for root in roots)
        ),
    )
    for table in schema.tables.values():
        for column in table.c:
            if isinstance(column.type, Numeric) and not isinstance(column.type, Float):
                column.type = SQLiteNumeric()
    return schema


def restore_missing_exams(previous: Path, current: Path) -> set[str]:
    """Seed only failed historical exam reads, keeping their original receipts."""
    with (
        closing(SQLiteModelStore(current, reset=False)) as store,
        store.transaction(),
        snapshot_connection(previous, read_only=True) as db,
        Session(bind=db) as source,
    ):
        failed = {
            term
            for term, rows in semester_fetches(store, CATALOG_EXAMS).items()
            if len(rows) == 1 and not rows[0].ok
        }
        if not failed:
            return set()
        schema = _source_schema(db, (CATALOG_EXAMS, CATALOG_SEMESTERS))
        terms = store.table(CATALOG_SEMESTERS)
        old = schema.tables[CATALOG_SEMESTERS]
        now = datetime.now(UTC)

        def ended(session, table):
            return {
                (str(row.id), row.start, row.end)
                for row in session.execute(
                    select(table.c.id, table.c.start, table.c.end)
                )
                if row.end and row.end < now.date().isoformat()
            }

        matching = ended(store.session, terms) & ended(source, old)
        wanted = {term for term, _, _ in matching if term in failed}
        if not wanted:
            return set()
        fetches = schema.tables["upstream_fetches"]
        successful = source.scalars(
            select(fetches.c.context)
            .where(
                fetches.c.source == CATALOG_EXAMS,
                fetches.c.context.in_([f"semester_id={term}" for term in wanted]),
            )
            .group_by(fetches.c.context)
            .having(func.count() == 1, func.min(fetches.c.ok) == 1)
        )
        recovered = {context.removeprefix("semester_id=") for context in successful}
        if recovered:
            _restore_scope(store, source, schema, CATALOG_EXAMS, recovered)
        return recovered


def _restore_curriculum(
    store: SQLiteModelStore, previous: Path, terms: set[str]
) -> None:
    with (
        snapshot_connection(previous, read_only=True) as db,
        Session(bind=db) as source,
    ):
        schema = _source_schema(db, (CATALOG_LESSONS, JW_SCHEDULES))
        for root in (CATALOG_LESSONS, JW_SCHEDULES):
            _restore_scope(store, source, schema, root, terms)
        keys = {
            f"jw_schedule_{prefix}_{term}"
            for term in terms
            for prefix in ("expected_chunk_count", "fetched_at")
        }
        current_metadata = store.table("metadata")
        store.session.execute(
            delete(current_metadata).where(current_metadata.c.key.in_(keys))
        )
        metadata = schema.tables["metadata"]
        store.put_metadata(
            dict(
                source.execute(
                    select(metadata.c.key, metadata.c.value).where(
                        metadata.c.key.in_(keys)
                    )
                ).all()
            )
        )


def finalize_snapshot(
    store: SQLiteModelStore,
    guesses: SQLiteGuessStore,
    builders: dict[str, dict[str, str]],
    previous: Path | None,
) -> None:
    known = set(
        read_metadata(store, "curriculum_successful_semester_ids")
        .get("curriculum_successful_semester_ids", "")
        .split(",")
    )

    def restore(terms: set[str]) -> set[str]:
        needed = terms & known
        if needed:
            if previous is None:
                formatted = ", ".join(sorted(needed))
                raise PreviousCurriculumRequiredError(
                    f"Need previous data for semester(s) {formatted}"
                )
            _restore_curriculum(store, previous, needed)
        return needed

    failed = {
        platform
        for platform, builder in (("catalog", "catalog_curriculum"), ("jw", "jw"))
        if builders.get(builder, {}).get("status") == "failed"
    }
    finalize_curriculum(store, guesses, restore_previous=restore, failed_sources=failed)


def _assemble(sections: dict[str, Path], build: Path, previous: Path | None) -> None:
    builders = {}
    for platform, part in sections.items():
        rows = _read_status(part)
        if rows.keys() != set(PLATFORM_BUILDERS[platform]):
            raise ValueError(f"Unexpected {platform} collector set")
        builders.update(rows)

    target = build / SNAPSHOT_FILENAME
    catalog = sections["catalog"] / SNAPSHOT_FILENAME
    shutil.copyfile(catalog, target)
    jw = sections["jw"] / SNAPSHOT_FILENAME
    if builders["jw"]["status"] == "ok":
        try:
            _import_jw(jw, target)
        except IntegrityError:
            # A backup from another collector run may reuse a synthetic row ID.
            _import_jw(jw, target, full=True)
    with (
        closing(SQLiteModelStore(target, reset=False)) as store,
        closing(SQLiteGuessStore(build / GUESSES_FILENAME)) as guesses,
        store.transaction(),
    ):
        for platform in RESULTS:
            _apply_result(store, sections[platform], platform, builders)
        for platform, tables in REQUIRED_TABLES.items():
            if any(not store.has_table(table) for table in tables):
                raise ValueError(f"Missing collected or cached {platform} data")
        finalize_snapshot(store, guesses, builders, previous)
        metadata = read_metadata(
            store,
            "generated_at",
            LAST_SUCCESS_PREFIX,
            "curriculum_unavailable_semester_ids",
            "curriculum_retained_semester_ids",
        )
        builders = collector_report(builders, metadata)
        store.put_metadata(
            {
                LAST_SUCCESS_PREFIX + name: row.get("lastSuccessfulAt", "")
                for name, row in builders.items()
            }
        )
        _write_blackboard_cache(store, build)
        if (
            builders["jw"]["status"] == "ok"
            and not metadata.get("curriculum_unavailable_semester_ids")
            and not metadata.get("curriculum_retained_semester_ids")
        ):
            (build / JW_CACHE_READY).touch()
    export_upstream_schemas(build / "schemas" / "upstream")
    status = {
        "generatedAt": metadata["generated_at"],
        "builders": builders,
        "health": build_health(builders),
    }
    (build / "build-status.json").write_text(
        json.dumps(status, indent=2) + "\n", encoding="utf-8"
    )


def merge(parts: Path, build: Path, *, previous: Path | None = None) -> None:
    if build.exists():
        raise ValueError("Assembly requires a fresh output directory")
    build.parent.mkdir(parents=True, exist_ok=True)
    sections = {platform: parts / f"static-{platform}" for platform in PLATFORMS}
    with TemporaryDirectory(dir=build.parent, prefix="static-assembly-") as scratch:
        staged = Path(scratch) / "build"
        staged.mkdir()
        _assemble(sections, staged, previous)
        staged.rename(build)


def _write_blackboard_cache(store: SQLiteModelStore, output: Path) -> None:
    resources = load_previous_resources(store)
    (output / BLACKBOARD_CACHE).write_text(
        json.dumps(resources, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=("extract", "merge", "blackboard-cache", "restore-exams")
    )
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--platform", choices=PLATFORMS)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    if args.command == "extract":
        if args.platform is None:
            parser.error("extract requires --platform")
        extract(args.source, args.target, args.platform)
    elif args.command == "restore-exams":
        recovered = restore_missing_exams(args.source, args.target)
        print(f"Restored {len(recovered)} historical exam semester(s)")
    elif args.command == "blackboard-cache":
        with closing(SQLiteModelStore(args.source, reset=False)) as store:
            _write_blackboard_cache(store, args.target)
    else:
        try:
            merge(args.source, args.target, previous=args.previous)
        except PreviousCurriculumRequiredError as error:
            print(error)
            raise SystemExit(75) from error


if __name__ == "__main__":
    main()
