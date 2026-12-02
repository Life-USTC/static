"""Fetch the exact classification sources used by the public course browser."""

from __future__ import annotations

from collections import defaultdict
from typing import NamedTuple

from sqlalchemy import Column, Index, Integer, Text, delete, select

from src.batch import fetch_in_batches
from src.http import RequestSession
from src.platforms.catalog.api import catalog_json
from src.school_core import decide, request, request_json
from src.sqlite_store import SQLiteModelStore

CATALOG_GROUP_ENTRIES = "catalog_teach_course_group_entries"
CATALOG_GROUP_ENDPOINTS = "catalog_teach_course_group_endpoints"
CATALOG_GROUPS = "catalog_teach_course_groups"
CATALOG_GROUP_MEMBERS = "catalog_teach_course_group_members"

_MAX_CONCURRENT_REQUESTS = 3
_BATCH_INTERVAL_SECONDS = 0.15


class _CatalogEntry(NamedTuple):
    route_key: str
    source_kind: str
    source_ids: tuple[str, ...]
    name_cn: str
    name_en: str


async def _discover_browser_registry(
    session: RequestSession,
    *,
    revalidate: bool = False,
) -> tuple[str, tuple[_CatalogEntry, ...]]:
    async def fetch(operation: str, **args):
        response = await request(
            session,
            operation,
            {**args, "revalidate": revalidate},
            timeout=30_000,
            transient_retries=1,
        )
        return response.url, await response.text()

    page_url, html = await fetch("catalog.registryPage")
    source = await decide("catalog.registryModule", {"url": page_url, "body": html})
    script_url, script = await fetch(
        "catalog.registryScript", base=page_url, source=source
    )
    rows = await decide("catalog.registryEntries", {"url": script_url, "body": script})
    return script_url, tuple(
        _CatalogEntry(
            row["route_key"],
            row["source_kind"],
            tuple(row["source_ids"]),
            row["name_cn"],
            row["name_en"],
        )
        for row in rows
    )


# The browser translates these source department group keys before merging.
_DEPARTMENT_GROUP_LABELS = {
    "学科群": "学科群基础课程",
    "专业核心": "专业核心课程",
    "专业方向": "专业方向课程",
}


# Columns after the common fetch and position fields, in insertion order.
_COLUMNS = {
    CATALOG_GROUP_ENTRIES: {
        "route_key": Text,
        "route_position": Integer,
        "source_position": Integer,
        "name_cn": Text,
        "name_en": Text,
    },
    CATALOG_GROUP_ENDPOINTS: {"payload_json": Text},
    CATALOG_GROUPS: {
        "group_path_json": Text,
        "parent_group_path_json": Text,
        "group_key": Text,
        "group_kind": Text,
        "group_position": Integer,
        "member_count": Integer,
        "display_label_cn": Text,
    },
    CATALOG_GROUP_MEMBERS: {
        "group_path_json": Text,
        "course_code": Text,
        "member_position": Integer,
        "payload_json": Text,
    },
}


def _project(kind: str, id_: str, payload: object, url: str) -> tuple[list, list, list]:
    groups, members = [], []

    def walk(parent: tuple[str, ...], children: dict) -> None:
        for position, (label, value) in enumerate(children.items()):
            path = (*parent, label)
            if not isinstance(value, (dict, list)):
                raise ValueError(f"Invalid course group {path} from {url}")
            display = label if label or kind == "public" else "其他单位"
            if kind == "department":
                display = _DEPARTMENT_GROUP_LABELS.get(label, display)
            if kind == "public" and id_ == "66" and parent == ("体育选项",):
                display = f"体育选项 - {label}"
            is_array = isinstance(value, list)
            encoded = catalog_json(path)
            group = (
                encoded,
                catalog_json(parent),
                label,
                "array" if is_array else "object",
                position,
                len(value) if is_array else 0,
                display,
            )
            groups.append(group)
            if not is_array:
                walk(path, value)
                continue
            for ordinal, row in enumerate(value):
                code = row.get("number") if isinstance(row, dict) else None
                if not isinstance(code, str) or not code or code != code.strip():
                    raise ValueError(f"Invalid course code in {path} from {url}")
                members.append((encoded, code, ordinal, catalog_json(row)))

    if isinstance(payload, dict):
        walk((), payload)
    elif payload != []:
        raise ValueError(f"Expected a grouped object or empty array from {url}")
    return [(catalog_json(payload),)], groups, members


def _requires_confirmation(store: SQLiteModelStore, sources: dict) -> bool:
    if not store.has_table(CATALOG_GROUP_ENTRIES):
        return False
    current = {
        (kind, id_, row[0]) for (kind, id_), rows in sources.items() for row in rows
    }
    entries = store.table(CATALOG_GROUP_ENTRIES)
    previous = store.session.execute(
        select(entries.c.source_kind, entries.c.source_id, entries.c.route_key)
    )
    return any(link not in current for link in previous)


def _persist(store: SQLiteModelStore, registry_url: str, snapshots: list) -> None:
    db = store.session
    with store.transaction():
        inserts = []
        for name, fields in _COLUMNS.items():
            table = store.register_table(
                name,
                Column("store_id", Integer, primary_key=True, nullable=True),
                Column("fetch_id", Integer, nullable=False),
                Column("position", Integer, nullable=False),
                Column("source_kind", Text),
                Column("source_id", Text),
                *(Column(field, type_) for field, type_ in fields.items()),
                sqlite_autoincrement=True,
            )
            columns = ("fetch_id", "position", "source_kind", "source_id", *fields)
            inserts.append((table.insert(), columns))
            db.execute(delete(table))
        fetches = store.table("upstream_fetches")
        db.execute(delete(fetches).where(fetches.c.source == CATALOG_GROUPS))
        for (kind, id_), url, rows in snapshots:
            fetch_id = store.record_fetch(
                source=CATALOG_GROUPS,
                method="GET",
                url=url,
                context={"source_kind": kind, "source_id": id_},
            )
            for (statement, columns), records in zip(inserts, rows, strict=True):
                data = [
                    dict(
                        zip(columns, (fetch_id, position, kind, id_, *row), strict=True)
                    )
                    for position, row in enumerate(records)
                ]
                if data:
                    db.execute(statement, data)
        members = store.table(CATALOG_GROUP_MEMBERS)
        Index(f"{members.name}_course_code_idx", members.c.course_code).create(
            db.connection(), checkfirst=True
        )
        Index(
            f"{members.name}_source_path_idx",
            members.c.source_kind,
            members.c.source_id,
            members.c.group_path_json,
        ).create(db.connection(), checkfirst=True)
        store.update_table_counts(_COLUMNS)
        store.put_metadata({f"{CATALOG_GROUPS}_registry_source": registry_url})


async def refresh_catalog_groups(
    session: RequestSession, store: SQLiteModelStore
) -> None:
    """Fetch each endpoint once and replace the classification snapshot atomically."""
    registry_url, entries = await _discover_browser_registry(session)
    sources = defaultdict(list)
    for position, entry in enumerate(entries):
        for ordinal, id_ in enumerate(entry.source_ids):
            sources[entry.source_kind, id_].append(
                (entry.route_key, position, ordinal, entry.name_cn, entry.name_en)
            )
    if _requires_confirmation(store, sources):
        registry_url, confirmed = await _discover_browser_registry(
            session, revalidate=True
        )
        if confirmed != entries:
            raise ValueError("Smaller school catalog registry could not be confirmed")

    async def fetch(source: tuple[str, str]) -> tuple:
        kind, id_ = source
        url, payload = await request_json(
            session,
            "catalog.courseGroup",
            {"kind": kind, "id": id_},
            include_url=True,
            timeout=60_000,
            transient_retries=1,
        )
        return source, url, (sources[source], *_project(kind, id_, payload, url))

    snapshots = await fetch_in_batches(
        fetch, sources, _MAX_CONCURRENT_REQUESTS, _BATCH_INTERVAL_SECONDS
    )
    if not any(rows[-1] for _, _, rows in snapshots):
        raise ValueError("The official course browser returned no group memberships")
    _persist(store, registry_url, snapshots)
