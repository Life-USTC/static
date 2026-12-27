from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, JsonValue
from sqlalchemy import Column, ForeignKey, Integer, Text, bindparam, delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from src.batch import fetch_in_batches
from src.http import RequestSession
from src.platforms.passport import (
    USTCSession,
    _service_redirects,
)
from src.platforms.young_archive import published_young_series_ids
from src.platforms.young_series import (
    YoungSeriesResult,
    apply_young_series,
    fetch_young_series,
    young_catalog_fields,
)
from src.platforms.young_title_history import (
    TITLE_HISTORY_FILTER,
    YoungTitleHistory,
    is_student_ended_record,
    store_young_title_history,
)
from src.school_core import (
    decide,
    decide_sync,
    describe,
    request_json,
    resource_url,
    source_url,
)
from src.sqlite_store import SNAPSHOT_FILENAME, SQLiteModelStore
from src.utils.tools import BUILD_DIR

YOUNG_PAGE_SIZE = 3000
YOUNG_ACTIVE_ENDPOINT = "active"
YOUNG_ENDED_ENDPOINT = "ended"
YOUNG_ACTIVE_SOURCE = "young_mobile_item_enrolment_list"
YOUNG_ENDED_SOURCE = "young_mobile_item_end_list"
YOUNG_NAMES_SOURCE = "young_referenced_organization_names"
YOUNG_EVENT_PAYLOADS = "young_event_payloads"
YOUNG_NAMES_SCOPE = "session-visible-tree/referenced-young-records-only"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class YoungReferencedNames:
    names: dict[str, str]
    response_sha256: str
    observed_at: str


class YoungResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    active: dict[str, JsonValue]
    ended: dict[str, JsonValue]
    names: YoungReferencedNames | None
    names_fetch_failed: bool
    synced_at: str
    series: YoungSeriesResult | None = None
    title_history: YoungTitleHistory | None = None


def _young_reference_args(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "records": [
            {key: record.get(key) for key in ("organizer", "sponsor")}
            for record in records
        ]
    }


def _young_referenced_ids(
    records: list[dict[str, Any]],
) -> tuple[set[str], bool]:
    result = decide_sync("young.references", _young_reference_args(records))
    return set(result["ids"]), result["complete"]


def _referenced_tree_names(payload: object, references: set[str]) -> dict[str, str]:
    return decide_sync(
        "young.tree_names", {"payload": payload, "references": sorted(references)}
    )


async def _fetch_young_referenced_names(
    session: RequestSession, references: set[str]
) -> YoungReferencedNames:
    controls = await decide("young.browser")
    spec = await describe(
        "young.tree_request",
        {"token": session.client.headers.get(controls["auth_header"], "")},
    )
    tree_url = spec["url"]
    async with session.client.stream(
        "GET", tree_url, follow_redirects=False
    ) as response:
        if response.status_code != 200:
            raise ValueError("Young organization tree did not return HTTP success")
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            raw.extend(chunk)
            if len(raw) > controls["tree_max_bytes"]:
                raise ValueError("Young organization tree exceeds the parse limit")
    return YoungReferencedNames(
        names=await decide(
            "young.tree_names",
            {"payload": json.loads(raw), "references": sorted(references)},
        ),
        response_sha256=hashlib.sha256(raw).hexdigest(),
        observed_at=datetime.now(UTC).isoformat(),
    )


def _refresh_young_referenced_names(
    store: SQLiteModelStore,
    references: set[str],
    *,
    complete: bool,
    observation: YoungReferencedNames | None,
    status: str,
) -> None:
    if not complete and not references and observation is None:
        store.put_metadata(
            {
                "young_names_last_attempt": "references_unknown",
                "young_names_reference_complete": 0,
                "young_names_reference_count": 0,
            }
        )
        logger.info(
            "Young referenced names result: referenceComplete=%s referencedCount=%d "
            "freshMatchedCount=%d status=%s",
            False,
            0,
            0,
            "references_unknown",
        )
        return
    names = store.register_table(
        YOUNG_NAMES_SOURCE,
        Column("id", Text, primary_key=True, nullable=True),
        Column("title", Text, nullable=False),
        Column("fetch_id", Integer, ForeignKey("upstream_fetches.id"), nullable=False),
    )
    # Complete reference scope is enforced outside the optional fresh-observation
    # savepoint. Partial scope can add positives, never prune the previous cohort.
    if complete:
        previous = store.session.scalars(select(names.c.id))
        obsolete = [
            {"old_id": identifier}
            for identifier in previous
            if identifier not in references
        ]
        if obsolete:
            store.session.execute(
                delete(names).where(names.c.id == bindparam("old_id")), obsolete
            )
    cohort = json.dumps(sorted(references), ensure_ascii=False, separators=(",", ":"))
    store.put_metadata(
        {
            "young_names_reference_sha256": hashlib.sha256(cohort.encode()).hexdigest(),
            "young_names_reference_count": len(references),
            "young_names_reference_complete": int(complete),
        }
    )
    fresh_matched = 0
    if observation is not None:
        try:
            with store.savepoint():
                if not observation.names.keys() <= references:
                    raise ValueError(
                        "Young organization names exceed the reference scope"
                    )
                fetch_id = store.record_fetch(
                    source=YOUNG_NAMES_SOURCE,
                    method="GET",
                    url=source_url("young.tree"),
                    fetched_at=observation.observed_at,
                    context={
                        "response_sha256": observation.response_sha256,
                        "observed_at": observation.observed_at,
                        "scope": YOUNG_NAMES_SCOPE,
                    },
                )
                if observation.names:
                    statement = sqlite_insert(names)
                    store.session.execute(
                        statement.on_conflict_do_update(
                            index_elements=[names.c.id],
                            set_={
                                "title": statement.excluded.title,
                                "fetch_id": statement.excluded.fetch_id,
                            },
                        ),
                        [
                            {"id": key, "title": title, "fetch_id": fetch_id}
                            for key, title in observation.names.items()
                        ],
                    )
                # Unmatched but still-referenced cached rows keep their original
                # title/fetch. Only genuinely orphaned directory fetches are removed.
                fetches = store.table("upstream_fetches")
                orphan_fetches = list(
                    store.session.scalars(
                        select(fetches.c.id).where(
                            fetches.c.source == YOUNG_NAMES_SOURCE,
                            fetches.c.id != fetch_id,
                            fetches.c.id.not_in(select(names.c.fetch_id)),
                        )
                    )
                )
                store.delete_fetches(orphan_fetches)
                store.put_metadata(
                    {
                        "young_names_response_sha256": observation.response_sha256,
                        "young_names_observed_at": observation.observed_at,
                        "young_names_scope": YOUNG_NAMES_SCOPE,
                    }
                )
        except SQLAlchemyError:
            raise
        except Exception:
            status = "write_failed"
            logger.warning("Young referenced organization names: write_failed")
        else:
            fresh_matched = len(observation.names)
            status = (
                "ok"
                if complete and references <= observation.names.keys()
                else "partial"
            )
    store.put_metadata({"young_names_last_attempt": status})
    logger.info(
        "Young referenced names result: referenceComplete=%s referencedCount=%d "
        "freshMatchedCount=%d status=%s",
        complete,
        len(references),
        fresh_matched,
        status,
    )


def _young_records(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return payload["result"].get("records") or []


def _store_young_event_payload(
    store: SQLiteModelStore,
    *,
    source: str,
    endpoint: str,
    payload: dict[str, Any],
    list_type: str,
    page_size: int,
    synced_at: str,
) -> int:
    if payload.get("success") is not True:
        raise ValueError(f"Young endpoint {endpoint} reported an unsuccessful result")
    page = decide_sync("young.event_page", {"payload": payload, "list": endpoint})
    total = page["total"]
    count = len(page["ids"])
    if count != total:
        raise ValueError(
            f"Young endpoint {endpoint} returned {count} records for total {total}"
        )
    fetch_id = store.record_fetch(
        source=source,
        method="GET",
        url=_young_api_url(endpoint, {"pageNo": 1, "pageSize": page_size}),
        context={"list_type": list_type, "page_size": page_size},
        fetched_at=synced_at,
    )
    store.store_json_response(
        table_name=source,
        payload=payload,
        fetch_id=fetch_id,
        context={"list_type": list_type},
    )
    # SQLite column affinity and child tables cannot round-trip JSON types.
    # Keep the original event object alongside the relational projection.
    raw_events = store.register_table(
        YOUNG_EVENT_PAYLOADS,
        Column(
            "fetch_id", Integer, ForeignKey("upstream_fetches.id"), primary_key=True
        ),
        Column("young_id", Text, primary_key=True),
        Column("payload_json", Text, nullable=False),
    )
    if count:
        store.session.execute(
            raw_events.insert(),
            [
                {
                    "fetch_id": fetch_id,
                    "young_id": young_id,
                    "payload_json": json.dumps(
                        record,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        allow_nan=False,
                    ),
                }
                for young_id, record in zip(
                    page["ids"], _young_records(payload), strict=True
                )
            ],
        )
    store.put_metadata(
        {
            f"{source}_record_count": count,
            f"{source}_total": total,
        }
    )
    return count


def _young_api_url(endpoint: str, params: dict[str, int | str]) -> str:
    return source_url("young.events", {"list": endpoint, **params})


async def _young_http_token(session: RequestSession, host: str) -> str | None:
    client = session.client
    previous_cookies = httpx.Cookies(client.cookies)
    token = None
    try:
        async with asyncio.timeout(session.timeout_ms / 1000):
            responses = await _service_redirects(
                client, await resource_url("young.sso"), host
            )
            callback = responses[-1]
            if callback.status_code != 200:
                return None
            exchange = await describe(
                "young.session_exchange", {"callback_url": str(callback.url)}
            )
            # A CAS ticket can be redeemed once.
            response = await client.get(
                exchange["url"], headers=exchange.get("headers"), follow_redirects=False
            )
            if response.status_code != 200:
                return None
            token = await decide("young.session_token", {"payload": response.json()})
    except (TimeoutError, httpx.TimeoutException):
        raise
    except (httpx.RequestError, httpx.InvalidURL, ValueError) as error:
        logger.info("Young HTTP sign-in interrupted: %s", type(error).__name__)
    finally:
        if token is None:
            client.cookies.clear()
            client.cookies.update(previous_cookies)
    return token


async def _prepare_young_session(session: RequestSession) -> bool:
    controls = await decide("young.browser")
    signup = await resource_url("young.signup")
    started = monotonic()
    host = httpx.URL(signup).host
    try:
        token = await _young_http_token(session, host)
    except (TimeoutError, httpx.TimeoutException):
        # Restart CAS after cookie rollback. Never replay a one-use ticket.
        logger.info("Young HTTP sign-in timed out, requesting a fresh ticket")
        token = await _young_http_token(session, host)
    if token is None:
        raise RuntimeError("Young rejected the portal identity")
    logger.info("Young sign-in completed over HTTP in %.1fs", monotonic() - started)

    # HTTPX keeps custom headers on redirects. Keep the Young token on Young.
    session.client.follow_redirects = False
    session.client.headers[controls["auth_header"]] = token
    session.client.headers["referer"] = signup
    return True


async def _fetch_young_event_list(
    session: Any, *, endpoint: str, page_size: int = 3000, title: str | None = None
) -> dict[str, Any]:
    if page_size < 1:
        raise ValueError("Young page size must be positive")

    records: list[dict[str, Any]] = []
    first_payload: dict[str, Any] | None = None
    expected_total: int | None = None
    seen_ids: list[str] = []
    page_no = 1
    while True:
        params = {"list": endpoint, "pageNo": page_no, "pageSize": page_size}
        if title is None:
            payload = await request_json(session, "young.events", params)
        else:
            request = await describe("young.events", params)
            url = httpx.URL(request["url"]).copy_merge_params({"itemName": title})
            payload = await session.get_json(str(url))
        page = await decide(
            "young.event_page",
            {
                "payload": payload,
                "list": endpoint,
                "page_size": page_size,
                "prior_total": expected_total,
                "prior_ids": seen_ids,
            },
        )
        if first_payload is None:
            first_payload = payload
        records.extend(_young_records(payload))
        if page["done"]:
            first_payload["result"]["records"] = records
            return first_payload
        expected_total = page["total"]
        seen_ids.extend(page["ids"])
        page_no += 1


async def _fetch_young_title_search(session: RequestSession) -> list[dict] | None:
    try:
        payload = await _fetch_young_event_list(
            session, endpoint=YOUNG_ENDED_ENDPOINT, title=TITLE_HISTORY_FILTER
        )
        return _young_records(payload)
    except (httpx.HTTPError, RuntimeError, ValueError) as error:
        logger.warning(
            "Young student title search unavailable: %s", type(error).__name__
        )
        return None


async def collect_young() -> YoungResult:
    async with USTCSession(after_login_services=False) as session:
        await _prepare_young_session(session)

        async def fetch(endpoint: str) -> dict[str, Any]:
            return await _fetch_young_event_list(
                session, endpoint=endpoint, page_size=YOUNG_PAGE_SIZE
            )

        active, ended = await fetch_in_batches(
            fetch, [YOUNG_ACTIVE_ENDPOINT, YOUNG_ENDED_ENDPOINT], 2, 0.2
        )
        student_records = _young_records(active) + _young_records(ended)
        searched = await _fetch_young_title_search(session)
        eligible = [row for row in searched or [] if is_student_ended_record(row)]
        series = await fetch_young_series(
            session,
            student_records + eligible,
            published_parent_ids=await published_young_series_ids(),
        )
        if series is not None:
            logger.info(
                "Young series detail: %d confirmed parents, %d requests failed",
                len(series.parents),
                series.failed_count,
            )
            logger.info(
                "Young history: %d archived series checked, %d with sessions",
                series.archived_checked,
                series.archived_with_sessions,
            )
            student_records.extend(
                row for rows in series.parents.values() for row in rows
            )
        title_history = None
        if searched is not None:
            known = {row["id"] for row in student_records}
            supplemental = [
                young_catalog_fields(row) for row in eligible if row["id"] not in known
            ]
            title_history = YoungTitleHistory(
                matched_count=len(searched), records=supplemental
            )
            student_records.extend(supplemental)
            logger.info(
                "Young student title search: %d matched, %d additional, %d excluded",
                len(searched),
                len(supplemental),
                len(searched) - len(eligible),
            )
        reference_result = await decide(
            "young.references",
            _young_reference_args(student_records),
        )
        references = set(reference_result["ids"])
        names = None
        names_fetch_failed = False
        if references:
            try:
                async with asyncio.timeout(min(session.timeout_ms, 60_000) / 1_000):
                    names = await _fetch_young_referenced_names(session, references)
            except Exception:
                names_fetch_failed = True
                logger.warning("Young referenced organization names: fetch_failed")

    return YoungResult(
        active=active,
        ended=ended,
        names=names,
        names_fetch_failed=names_fetch_failed,
        synced_at=datetime.now(UTC).isoformat(),
        series=series,
        title_history=title_history,
    )


def apply_young(store: SQLiteModelStore, result: YoungResult) -> None:
    student_records = _young_records(result.active) + _young_records(result.ended)
    if result.series is not None:
        student_records.extend(
            apply_young_series(store, result.series, result.synced_at)
        )
    if result.title_history is not None:
        title_url = httpx.URL(
            _young_api_url(
                YOUNG_ENDED_ENDPOINT, {"pageNo": 1, "pageSize": YOUNG_PAGE_SIZE}
            )
        ).copy_merge_params({"itemName": TITLE_HISTORY_FILTER})
        store_young_title_history(
            store, result.title_history, str(title_url), result.synced_at
        )
        student_records.extend(result.title_history.records)
    references, references_complete = _young_referenced_ids(student_records)
    if result.series is not None and result.series.failed_count:
        references_complete = False
    store.delete_source_fetches(YOUNG_ACTIVE_SOURCE)
    active_count = _store_young_event_payload(
        store,
        source=YOUNG_ACTIVE_SOURCE,
        endpoint=YOUNG_ACTIVE_ENDPOINT,
        payload=result.active,
        list_type="active",
        page_size=YOUNG_PAGE_SIZE,
        synced_at=result.synced_at,
    )
    store.delete_source_fetches(YOUNG_ENDED_SOURCE)
    ended_count = _store_young_event_payload(
        store,
        source=YOUNG_ENDED_SOURCE,
        endpoint=YOUNG_ENDED_ENDPOINT,
        payload=result.ended,
        list_type="ended",
        page_size=YOUNG_PAGE_SIZE,
        synced_at=result.synced_at,
    )
    store.put_metadata(
        {
            "young_events_mode": "full",
            "young_events_synced_at": result.synced_at,
            "young_active_record_count": active_count,
            "young_active_total": active_count,
            "young_ended_record_count": ended_count,
            "young_ended_total": ended_count,
        }
    )
    _refresh_young_referenced_names(
        store,
        references,
        complete=references_complete,
        observation=result.names,
        status="fetch_failed" if result.names_fetch_failed else "no_references",
    )
    logger.info(
        "Stored %s active Young event(s) and %s ended event(s)",
        active_count,
        ended_count,
    )


async def make_young_events() -> None:
    result = await collect_young()
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    snapshot_path = BUILD_DIR / SNAPSHOT_FILENAME
    reuse_snapshot = snapshot_path.exists()

    with tempfile.TemporaryDirectory(
        dir=BUILD_DIR, prefix="young-refresh-"
    ) as temporary_dir:
        staged_snapshot_path = Path(temporary_dir) / SNAPSHOT_FILENAME
        if reuse_snapshot:
            shutil.copy2(snapshot_path, staged_snapshot_path)

        store = SQLiteModelStore(staged_snapshot_path, reset=not reuse_snapshot)
        try:
            with store.transaction():
                apply_young(store, result)
        finally:
            store.close()

        # The previous usable snapshot is untouched until both lists have been
        # fetched, validated, and committed to the staging database.
        os.replace(staged_snapshot_path, snapshot_path)
