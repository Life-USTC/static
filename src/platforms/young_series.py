"""Student-visible sessions expanded from a published Young series."""

import json
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, ConfigDict, JsonValue
from sqlalchemy import Column, ForeignKey, Integer, Text, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from src.batch import fetch_in_batches
from src.http import RequestSession
from src.school_core import decide, decide_sync
from src.sqlite_store import SQLiteModelStore

SERIES_SOURCE = "young_student_series_items"
SERIES_PATH = "item/scItem/selectSignChirdItem"
DETAIL_PATH = "item/scItem/queryById"
# Young exposes one detail endpoint per parent activity. Keep the request pool
# bounded while allowing the slow upstream to make progress on more parents at
# once. The stagger remains in place to avoid a burst at the service boundary.
SERIES_FETCH_CONCURRENCY = 6
SERIES_FETCH_INTERVAL = 0.9
ARCHIVED_PARENT_STATES = {
    "-3",
    "10",
    "26",
    "28",
    "30",
    "31",
    "32",
    "33",
    "34",
    "35",
    "40",
}

# The student endpoint includes workflow and budget fields beside the activity
# facts. Keep only the fields used for catalog display and import.
CATALOG_FIELDS = frozenset(
    [
        "id",
        "pid",
        "itemName",
        "itemCategory",
        "itemCategory_dictText",
        "module",
        "module_dictText",
        "form",
        "form_dictText",
        "activityLevel",
        "activityLevel_dictText",
        "businessDeptId",
        "businessDeptName",
        "bussinessDeptName",  # Alternate spelling used by the student API.
        "organizer",
        "organizer_dictText",
        "sponsor",
        "sponsor_dictText",
        "itemStatus",
        "itemStatus_dictText",
        "applyStatus",
        "needApply",
        "placeInfo",
        "pic",
        "validHour",
        "hours",
        "peopleNum",
        "applyNum",
        "st",
        "et",
        "applySt",
        "applyEt",
        "baseContent",
        "conceive",
        "nj",
        "duration",
        "serviceHour",
        "sumHours",
        "sumPersons",
        "partakeNum",
        "favCount",
        "itemLimitNum",
        "createTime",
        "auditTime",
        "updateTime",
        "itemLable",
        "applyRange",
        "rangeDeptIds",
        "needSignInfo",
        "attaType",
        "onlineStatus",
        "onlineMeetingApp",
        "ewSponsor",
    ]
)


class YoungSeriesResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    parents: dict[str, list[dict[str, JsonValue]]]
    failed_count: int
    archived_checked: int = 0
    archived_with_sessions: int = 0


def _series_url(api_base: str, parent_id: str) -> str:
    return f"{api_base}{SERIES_PATH}?{urlencode({'id': parent_id})}"


def young_catalog_fields(row: dict) -> dict[str, JsonValue]:
    selected = {key: value for key, value in row.items() if key in CATALOG_FIELDS}
    dto = row.get("itemPlaceDTO")
    if isinstance(dto, dict) and isinstance(dto.get("places"), list):
        selected["itemPlaceDTO"] = {
            "places": [
                {
                    key: value
                    for key, value in place.items()
                    if key in {"placeInfo", "placeSt", "placeEt"}
                }
                for place in dto["places"]
                if isinstance(place, dict)
            ]
        }
    return selected


def _student_sessions(payload: object, parent_id: str) -> list[dict[str, JsonValue]]:
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise ValueError("Young series request was unsuccessful")
    records = payload.get("result")
    if not isinstance(records, list):
        raise ValueError("Young series result must contain a list")

    sessions = []
    seen = set()
    for row in records:
        if not isinstance(row, dict) or row.get("pid") != parent_id:
            raise ValueError("Young series returned a session with a different parent")
        identifier = row.get("id")
        if (
            not isinstance(identifier, str)
            or not identifier
            or identifier == parent_id
            or identifier in seen
        ):
            raise ValueError("Young series returned an invalid or duplicate session ID")
        seen.add(identifier)
        if str(row.get("delFlag")) == "1" or any(
            str(row.get(key)) in {"-2", "-1"} for key in ("itemStatus", "examineStatus")
        ):
            continue
        sessions.append(young_catalog_fields(row))
    return sessions


async def fetch_young_series(
    session: RequestSession,
    student_records: list[dict],
    *,
    published_parent_ids: set[str] | None = None,
) -> YoungSeriesResult | None:
    parent_ids = {
        str(row["id"])
        for row in student_records
        if str(row.get("itemCategory")) == "1" and row.get("id")
    }
    archived_ids = (published_parent_ids or set()) - parent_ids
    if not parent_ids and not archived_ids:
        return None

    api_base = (await decide("young.browser"))["api_url"]

    async def fetch(parent_id: str):
        try:
            payload = await session.get_json(_series_url(api_base, parent_id))
            sessions = _student_sessions(payload, parent_id)
            if parent_id in archived_ids and sessions:
                details = await session.get_json(
                    f"{api_base}{DETAIL_PATH}?{urlencode({'id': parent_id})}"
                )
                if not _is_visible_archived_parent(details, parent_id):
                    return parent_id, None
            return parent_id, sessions
        except (httpx.HTTPError, RuntimeError, ValueError):
            return parent_id, None

    results = await fetch_in_batches(
        fetch,
        [*sorted(parent_ids), *sorted(archived_ids)],
        SERIES_FETCH_CONCURRENCY,
        SERIES_FETCH_INTERVAL,
    )
    parents = {key: rows for key, rows in results if rows is not None}
    return YoungSeriesResult(
        parents=parents,
        failed_count=len(results) - len(parents),
        archived_checked=len(archived_ids),
        archived_with_sessions=sum(bool(parents.get(key)) for key in archived_ids),
    )


def _is_visible_archived_parent(payload: object, parent_id: str) -> bool:
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return False
    item = payload.get("result")
    return (
        isinstance(item, dict)
        and item.get("id") == parent_id
        and str(item.get("itemCategory")) == "1"
        and str(item.get("delFlag")) == "0"
        and str(item.get("putaway")) == "0"
        and str(item.get("itemStatus")) in ARCHIVED_PARENT_STATES
        and str(item.get("examineStatus")) in ARCHIVED_PARENT_STATES
    )


def apply_young_series(
    store: SQLiteModelStore, result: YoungSeriesResult, synced_at: str
) -> list[dict[str, JsonValue]]:
    table = store.register_table(
        SERIES_SOURCE,
        Column("parent_id", Text, primary_key=True),
        Column("young_id", Text, primary_key=True),
        Column("payload_json", Text, nullable=False),
        Column("observed_at", Text, nullable=False),
        Column("fetch_id", Integer, ForeignKey("upstream_fetches.id"), nullable=False),
    )
    api_base = decide_sync("young.browser")["api_url"]
    fetches = store.table("upstream_fetches")
    if result.parents:
        old_fetches = list(
            store.session.scalars(
                select(fetches.c.id).where(
                    fetches.c.source == SERIES_SOURCE,
                    fetches.c.context.in_(
                        [f"parent_id={parent_id}" for parent_id in result.parents]
                    ),
                )
            )
        )
        store.delete_fetches(old_fetches)
    for parent_id, rows in result.parents.items():
        fetch_id = store.record_fetch(
            source=SERIES_SOURCE,
            method="GET",
            url=_series_url(api_base, parent_id),
            context={"parent_id": parent_id},
            fetched_at=synced_at,
        )
        if rows:
            store.session.execute(
                sqlite_insert(table),
                [
                    {
                        "parent_id": parent_id,
                        "young_id": row["id"],
                        "payload_json": json.dumps(
                            row,
                            ensure_ascii=False,
                            separators=(",", ":"),
                            allow_nan=False,
                        ),
                        "observed_at": synced_at,
                        "fetch_id": fetch_id,
                    }
                    for row in rows
                ],
            )
    store.put_metadata(
        {
            "young_series_confirmed_parents": len(result.parents),
            "young_series_failed_parents": result.failed_count,
            "young_series_archived_checked": result.archived_checked,
            "young_series_archived_with_sessions": result.archived_with_sessions,
        }
    )
    return [
        json.loads(value)
        for value in store.session.scalars(select(table.c.payload_json))
    ]
