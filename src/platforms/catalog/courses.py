"""Refresh the anonymous university course catalogue without class schedules."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from itertools import batched

import httpx
from sqlalchemy import delete, func, select

from src.batch import fetch_in_batches, refresh_due
from src.http import RequestSession
from src.models.api.catalog_api_teach_course_infos import TeachCourseInfosResponse
from src.models.api.catalog_api_teach_course_search import TeachCourseSearchResponse
from src.school_core import request_json, resource_url
from src.sqlite_store import SQLiteModelStore
from src.upstream_contracts import CATALOG_COURSE_INFOS, CATALOG_COURSE_SEARCH

DETAIL_BATCH_SIZE = 100
DETAIL_CONCURRENCY = 2
DETAIL_REQUEST_INTERVAL_SECONDS = 0.15
ABSENT = f"{CATALOG_COURSE_INFOS}_absent"
REQUEST_TIMEOUT_MS = 60_000
LOGGER = logging.getLogger(__name__)


async def _search(session, keyword="", *, transient_retries=1):
    payload = await request_json(
        session,
        "catalog.searchCourses",
        {"keyword": keyword},
        timeout=REQUEST_TIMEOUT_MS,
        transient_retries=transient_retries,
    )
    index = {}
    for row in TeachCourseSearchResponse.model_validate(payload).root:
        code = row.number
        if not code or code != code.strip():
            raise ValueError("The public course search returned an invalid course code")
        if index.get(code, row) != row:
            raise ValueError(f"Conflicting public course index records for {code!r}")
        index[code] = row
    return index


async def _confirm_shrink(session, previous, index):
    removed = sorted(previous.keys() - index.keys())
    checks = min(8, len(removed))
    for offset in range(checks):
        code = removed[offset * (len(removed) - 1) // max(1, checks - 1)]
        await asyncio.sleep(DETAIL_REQUEST_INTERVAL_SECONDS)
        if code in await _search(session, code):
            raise ValueError(f"Keyword search still returns missing {code!r}")
    await asyncio.sleep(DETAIL_REQUEST_INTERVAL_SECONDS)
    if await _search(session) != index:
        raise ValueError("The rechecked public index differs")


async def _details(session, requested, index):
    receipts, absent = [], set()

    async def fetch(codes):
        await asyncio.sleep(DETAIL_REQUEST_INTERVAL_SECONDS)
        url, payload = await request_json(
            session,
            "catalog.courseProfiles",
            {"codes": list(codes)},
            include_url=True,
            timeout=REQUEST_TIMEOUT_MS,
            transient_retries=1,
        )
        checked = {}
        for row in TeachCourseInfosResponse.model_validate(payload).root:
            if row.code not in codes or row.code in checked:
                raise ValueError(
                    "Public course details returned an unexpected or repeated code: "
                    f"{row.code!r}"
                )
            checked[row.code] = row
        receipts.append(
            (url, len(codes), [checked[code] for code in codes if code in checked])
        )
        return [code for code in codes if code not in checked]

    async def fetch_batch(batch):
        missing = await fetch(batch)
        if 1 < len(missing) < len(batch):
            missing = await fetch(missing)
        for code in sorted(missing, key=lambda code: not index[code].valid):
            if len(batch) > 1 and not await fetch([code]):
                continue
            if index[code].valid:
                raise ValueError(f"Active public course {code!r} has no detail")
            absent.add(code)

    await fetch_in_batches(
        fetch_batch,
        batched(requested, DETAIL_BATCH_SIZE, strict=False),
        DETAIL_CONCURRENCY,
        0,
    )
    return receipts, absent


def _delete_profiles(store: SQLiteModelStore, tables: set[str], discarded: list[int]):
    if not discarded:
        return
    # Remove descendants before deleting the selected profiles, without touching
    # other courses that share their original fetch receipt.
    root = CATALOG_COURSE_INFOS
    profiles = store.table(root)
    ids = func.json_each(json.dumps(discarded)).table_valued("value")
    filters = {root: profiles.c.store_id.in_(select(ids.c.value))}
    for child in sorted(tables, key=len):
        parents = [parent for parent in filters if child.startswith(parent + "_")]
        if parents:
            parent = max(parents, key=len)
            parent_table = store.table(parent)
            child_table = store.table(child)
            filters[child] = child_table.c.parent_store_id.in_(
                select(parent_table.c.store_id).where(filters[parent])
            )
    # Resolve child filters before deleting their ancestors.
    for name, scope in reversed(filters.items()):
        store.session.execute(delete(store.table(name)).where(scope))
    fetches = store.table("upstream_fetches")
    orphaned = list(
        store.session.scalars(
            select(fetches.c.id).where(
                fetches.c.source == root,
                fetches.c.id.not_in(select(profiles.c.fetch_id)),
            )
        )
    )
    store.delete_fetches(orphaned)


async def refresh_course_catalog(
    session: RequestSession, store: SQLiteModelStore
) -> None:
    db = store.session
    tables = set(store._tables_with_column("store_id"))
    searches, profiles = CATALOG_COURSE_SEARCH, CATALOG_COURSE_INFOS
    previous = {}
    if searches in tables:
        search = store.table(searches)
        previous = dict(
            db.execute(select(search.c.number, search.c.payload_json)).all()
        )
    saved = {}
    if profiles in tables:
        profile = store.table(profiles)
        fetches = store.table("upstream_fetches")
        rows = db.execute(
            select(profile.c.code, profile.c.store_id, fetches.c.fetched_at)
            .join(fetches, fetches.c.id == profile.c.fetch_id)
            .order_by(profile.c.fetch_id)
        )
        saved = {code: (id_, fetched) for code, id_, fetched in rows}
    metadata = store.table("metadata")
    raw_absent = db.scalar(select(metadata.c.value).where(metadata.c.key == ABSENT))
    absent = json.loads(raw_absent) if raw_absent is not None else {}

    try:
        index = await _search(session, transient_retries=2)
    except httpx.HTTPError as error:
        LOGGER.warning(
            "Initial public course index request failed (%s)", type(error).__name__
        )
        raise
    if not index:
        raise ValueError("Public course search returned an empty index")
    if len(index) * 100 < len(previous) * 98:
        await _confirm_shrink(session, previous, index)
    now = datetime.now(UTC)
    encoded = {
        code: row.model_dump_json(by_alias=True, exclude_unset=True)
        for code, row in index.items()
    }
    requested = [
        code
        for code, summary in encoded.items()
        if summary != previous.get(code)
        or refresh_due(code, saved.get(code, (None, absent.get(code)))[1], now)
    ]
    LOGGER.info(
        "Refreshing %d profiles for %d catalogue codes", len(requested), len(index)
    )
    receipts, missing = await _details(session, requested, index)
    retained = index.keys() - set(requested)
    discards = [id_ for code, (id_, _) in saved.items() if code not in retained]
    absent = {code: date for code, date in absent.items() if code in retained}
    absent.update(dict.fromkeys(sorted(missing), now.isoformat()))
    count = len(saved) - len(discards) + sum(len(rows) for _, _, rows in receipts)
    if count + len(absent) != len(index):
        raise RuntimeError("Public course catalogue reconciliation failed")

    search_url = (
        await resource_url("catalog.searchCourses") if encoded != previous else None
    )
    with store.transaction():
        store.register_response_model(
            table_name=profiles, response_model=TeachCourseInfosResponse
        )
        if search_url is not None:
            store.delete_source_fetches(searches)
            store.store_fetched_response(
                searches,
                search_url,
                TeachCourseSearchResponse(list(index.values())),
            )
        _delete_profiles(store, tables, discards)
        for url, size, rows in receipts:
            store.store_fetched_response(
                profiles,
                url,
                TeachCourseInfosResponse(rows),
                method="POST",
                context={"requested": size, "returned": len(rows)},
            )
        store.put_metadata(
            {
                f"{searches}_count": len(index),
                f"{profiles}_count": count,
                f"{profiles}_absent_count": len(absent),
                ABSENT: json.dumps(absent, ensure_ascii=False),
            }
        )
