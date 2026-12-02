"""Refresh public study plans and keep their course associations in the snapshot."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from typing import Annotated, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, Strict, TypeAdapter
from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    Text,
    delete,
    null,
    select,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from src.batch import fetch_in_batches, refresh_due
from src.http import RequestSession
from src.platforms.catalog.api import catalog_json
from src.sqlite_store import SQLiteModelStore

_SOURCE = "https://catalog.ustc.edu.cn/api/teach"
PROGRAM_TREE_URL = f"{_SOURCE}/program/tree"
PROGRAM_INFO_URL = f"{_SOURCE}/program/info"
COURSE_MODULE_URL = f"{_SOURCE}/course-module/info"
PROGRAM_TREE_TABLE = "catalog_teach_program_tree"
PROGRAM_INFO_TABLE = "catalog_teach_program_info"
COURSE_MODULE_TABLE = "catalog_teach_course_module_info"
PROGRAM_COURSES_TABLE = "catalog_teach_program_courses"
FETCH_CONCURRENCY = 4
FETCH_INTERVAL_SECONDS = 0.22


type PlanSummary = tuple[int, int, str, str | None, str]
type Id = Annotated[PositiveInt, Strict()]


class _Module(BaseModel):
    id: Id
    public: Id | None = None
    courses: list[dict] | None = None


class _Node(BaseModel):
    module: _Module = Field(alias="self")
    children: list[_Node] | None = None


_NODES = TypeAdapter(list[_Node])


class Resource(NamedTuple):
    payload_json: str
    fetch_id: int | None = None
    fresh: bool = False
    summary_json: str | None = None


class _TreeRecord(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: Id


class _Plan(_TreeRecord):
    grade: str
    train_type: str | None = Field(default=None, alias="trainType")


class _Major(_TreeRecord):
    programs: list[_Plan]


class _Department(_TreeRecord):
    majors: dict[str, _Major]


_TREE = TypeAdapter(dict[str, _Department])


def _index(tree: object) -> dict[int, PlanSummary]:
    programs = {}
    for department in _TREE.validate_python(tree).values():
        department_summary = department.model_dump(
            exclude={"majors"}, exclude_unset=True
        )
        for major in department.majors.values():
            major_summary = major.model_dump(exclude={"programs"}, exclude_unset=True)
            for plan in major.programs:
                summary = catalog_json(
                    {
                        "department": department_summary,
                        "major": major_summary,
                        "program": plan.model_dump(exclude_unset=True, by_alias=True),
                    },
                    sort_keys=True,
                )
                entry = (department.id, major.id, plan.grade, plan.train_type, summary)
                if programs.setdefault(plan.id, entry) != entry:
                    raise ValueError(f"Plan {plan.id} has conflicting tree entries")
    if not programs:
        raise ValueError("The public program index contained no study plans")
    return programs


def _references(nodes: Iterable[_Node]) -> Iterator[int]:
    for node in nodes:
        if node.module.public is not None and node.module.public != node.module.id:
            yield node.module.public
        yield from _references(node.children or ())


async def _fetch(session: RequestSession, url: str) -> object:
    return await session.get_json(url, timeout=30_000, transient_retries=1)


async def _fetch_resources(
    session: RequestSession,
    url: str,
    ids: Iterable[int],
) -> dict[int, Resource]:
    async def fetch(id_: int) -> tuple[int, Resource]:
        address = f"{url}/{id_}"
        payload = await _fetch(session, address)
        if not isinstance(payload, dict):
            raise ValueError(f"{address} must return a JSON object")
        return id_, Resource(catalog_json(payload))

    return dict(
        await fetch_in_batches(
            fetch,
            sorted(ids),
            FETCH_CONCURRENCY,
            FETCH_INTERVAL_SECONDS * FETCH_CONCURRENCY,
        )
    )


def _cached(
    store: SQLiteModelStore, table: str, id_column: str, now: datetime
) -> dict[int, Resource]:
    if not store.has_table(table):
        return {}

    data = store.table(table)
    fetch = store.table("upstream_fetches")
    summary = data.c.summary_json if table == PROGRAM_INFO_TABLE else null()
    return {
        id_: Resource(
            payload, fetch_id, not refresh_due(f"{table}/{id_}", fetched, now), index
        )
        for id_, payload, fetch_id, fetched, index in store.session.execute(
            select(
                data.c[id_column],
                data.c.payload_json,
                fetch.c.id,
                fetch.c.fetched_at,
                summary,
            ).join(fetch, fetch.c.id == data.c.fetch_id)
        )
    }


def _memberships(
    nodes: Iterable[_Node],
    public_modules: dict[int, _Node],
    path: tuple[int, ...] = (),
    public_module_id: int | None = None,
) -> Iterator[tuple]:
    for node in nodes:
        module = node.module
        module_path = (*path, module.id)
        path_json = catalog_json(module_path)
        for course_position, item in enumerate(module.courses or ()):
            course = item.get("course")
            if course is None:
                continue
            if not isinstance(course, dict):
                raise ValueError("Study plan membership course must be an object")
            code = course.get("code")
            if code is None or code == "":
                continue
            if not isinstance(code, str):
                raise ValueError("Study plan course.code must be text")
            yield (
                code,
                course.get("id"),
                module.id,
                public_module_id,
                path_json,
                course_position,
                item.get("compulsory"),
                catalog_json(item.get("terms")),
            )
        yield from _memberships(
            node.children or (), public_modules, module_path, public_module_id
        )
        public_id = module.public
        if public_id is not None and public_id not in module_path:
            yield from _memberships(
                [public_modules[public_id]], public_modules, module_path, public_id
            )


def _create_tables(store: SQLiteModelStore) -> None:
    fetches = store.table("upstream_fetches")

    def origin():
        return Column("fetch_id", Integer, ForeignKey(fetches.c.id), nullable=False)

    tree_id = Column("id", Integer, primary_key=True, nullable=True)
    store.register_table(
        PROGRAM_TREE_TABLE,
        tree_id,
        origin(),
        Column("payload_json", Text, nullable=False),
        CheckConstraint(tree_id == 1),
    )
    programs = store.register_table(
        PROGRAM_INFO_TABLE,
        Column("program_id", Integer, primary_key=True, nullable=True),
        origin(),
        Column("department_id", Integer, nullable=False),
        Column("major_id", Integer, nullable=False),
        Column("grade", Text, nullable=False),
        Column("train_type", Text),
        Column("summary_json", Text, nullable=False),
        Column("payload_json", Text, nullable=False),
    )
    modules = store.register_table(
        COURSE_MODULE_TABLE,
        Column("module_id", Integer, primary_key=True, nullable=True),
        origin(),
        Column("payload_json", Text, nullable=False),
    )
    courses = store.register_table(
        PROGRAM_COURSES_TABLE,
        Column(
            "program_id", Integer, ForeignKey(programs.c.program_id), primary_key=True
        ),
        Column("position", Integer, primary_key=True),
        Column("course_code", Text, nullable=False),
        Column("course_id", Integer),
        Column("module_id", Integer, nullable=False),
        Column("public_module_id", Integer, ForeignKey(modules.c.module_id)),
        Column("module_path_json", Text, nullable=False),
        Column("course_position", Integer, nullable=False),
        Column("compulsory", Integer),
        Column("terms_json", Text, nullable=False),
    )
    Index(f"{courses.name}_code", courses.c.course_code, courses.c.program_id).create(
        store.session.connection(), checkfirst=True
    )


def _save_resources(
    store: SQLiteModelStore,
    table: str,
    url: str,
    resources: dict[int, Resource],
    previous: dict[int, Resource],
    index: dict[int, PlanSummary] | None = None,
) -> None:
    db = store.session
    data = store.table(table)
    id_column = data.c.module_id if index is None else data.c.program_id
    if removed := previous.keys() - resources.keys():
        db.execute(delete(data).where(id_column.in_(removed)))

    for id_, resource in resources.items():
        if resource.fetch_id is None:
            fetch_id = store.record_fetch(
                source=table, method="GET", url=f"{url}/{id_}"
            )
            row = {
                id_column.key: id_,
                "fetch_id": fetch_id,
                "payload_json": resource.payload_json,
            }
            if index is not None:
                row.update(
                    zip(
                        (
                            "department_id",
                            "major_id",
                            "grade",
                            "train_type",
                            "summary_json",
                        ),
                        index[id_],
                        strict=True,
                    )
                )
            db.execute(sqlite_insert(data).prefix_with("OR REPLACE"), row)


async def refresh_study_plans(session: RequestSession, store: SQLiteModelStore) -> None:
    """Refresh the public program index, plan details and reachable public modules."""
    now = datetime.now(UTC)
    tree = await _fetch(session, PROGRAM_TREE_URL)
    index = _index(tree)
    old_programs = _cached(store, PROGRAM_INFO_TABLE, "program_id", now)
    old_modules = _cached(store, COURSE_MODULE_TABLE, "module_id", now)
    if (
        old_programs.keys() - index.keys()
        and _index(await _fetch(session, PROGRAM_TREE_URL)) != index
    ):
        raise ValueError("A smaller public program index could not be confirmed")

    programs = {
        id_: previous
        for id_, previous in old_programs.items()
        if id_ in index and previous.summary_json == index[id_][-1] and previous.fresh
    }
    missing = index.keys() - programs.keys()
    programs.update(await _fetch_resources(session, PROGRAM_INFO_URL, missing))
    plan_roots = {
        id_: _NODES.validate_python(json.loads(resource.payload_json).get("moduleTree"))
        for id_, resource in programs.items()
    }
    pending = {ref for roots in plan_roots.values() for ref in _references(roots)}
    modules, module_payloads = {}, {}
    fresh_modules = {id_ for id_, resource in old_modules.items() if resource.fresh}
    while pending:
        fresh = {id_: old_modules[id_] for id_ in pending if id_ in fresh_modules}
        batch = fresh | await _fetch_resources(
            session, COURSE_MODULE_URL, pending - fresh.keys()
        )
        modules.update(batch)
        for id_, resource in batch.items():
            node = _Node.model_validate_json(resource.payload_json)
            if node.module.id != id_:
                raise ValueError(
                    "Public module response does not match the requested ID"
                )
            module_payloads[id_] = node
        pending = (
            set(_references(module_payloads[id_] for id_ in batch)) - modules.keys()
        )

    changed = any(
        {id_: resource.payload_json for id_, resource in old.items()}
        != {id_: resource.payload_json for id_, resource in new.items()}
        for old, new in ((old_programs, programs), (old_modules, modules))
    )
    db = store.session
    with store.savepoint():
        _create_tables(store)
        tree_fetch = store.record_fetch(
            source=PROGRAM_TREE_TABLE, method="GET", url=PROGRAM_TREE_URL
        )
        db.execute(
            sqlite_insert(store.table(PROGRAM_TREE_TABLE)).prefix_with("OR REPLACE"),
            {"id": 1, "fetch_id": tree_fetch, "payload_json": catalog_json(tree)},
        )
        courses = store.table(PROGRAM_COURSES_TABLE)
        if changed:
            db.execute(delete(courses))
        plan_args = PROGRAM_INFO_TABLE, PROGRAM_INFO_URL, programs, old_programs, index
        module_args = COURSE_MODULE_TABLE, COURSE_MODULE_URL, modules, old_modules
        _save_resources(store, *plan_args)
        _save_resources(store, *module_args)
        if changed:
            columns = tuple(column.key for column in courses.columns)
            memberships = [
                dict(zip(columns, (id_, position, *row), strict=True))
                for id_, roots in plan_roots.items()
                for position, row in enumerate(_memberships(roots, module_payloads))
            ]
            if memberships:
                db.execute(courses.insert(), memberships)
        fetches = store.table("upstream_fetches")
        for table in (PROGRAM_TREE_TABLE, PROGRAM_INFO_TABLE, COURSE_MODULE_TABLE):
            db.execute(
                delete(fetches).where(
                    fetches.c.source == table,
                    fetches.c.id.not_in(select(store.table(table).c.fetch_id)),
                )
            )
        store.update_table_counts(
            (PROGRAM_INFO_TABLE, COURSE_MODULE_TABLE, PROGRAM_COURSES_TABLE)
        )
