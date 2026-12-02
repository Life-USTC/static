import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from typing import Any
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

from bs4 import BeautifulSoup
from sqlalchemy import Column, ForeignKey, Integer, Text, func, literal, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from src.batch import fetch_in_batches, refresh_due
from src.curriculum import (
    JW_SCHEDULE_CHUNK_SIZE,
    JW_SCHEDULE_TABLE_URL,
    UPSTREAM_UNAVAILABLE,
    SemesterFetch,
    complete_jw_chunks,
    expected_jw_chunks_key,
    read_metadata,
    semester_fetches,
    semester_id_list,
    unavailable_error,
    within_cache_age,
)
from src.http import RequestSession
from src.models.api.jw_for_std_lesson_search_semester import FieldPage, RoomType
from src.models.api.jw_ws_schedule_table_datum import JwWsScheduleTableDatumResponse
from src.observed_contracts import ObservedContractCollector
from src.sqlite_store import SQLiteModelStore
from src.upstream_contracts import JW_SCHEDULES

_jw_user_id_cache: WeakKeyDictionary[RequestSession, str] = WeakKeyDictionary()


async def _get_jw_user_id(session: RequestSession) -> str:
    if user_id := _jw_user_id_cache.get(session):
        return user_id

    response = await session.get("https://jw.ustc.edu.cn/for-std/course-select")
    user_id = urlsplit(response.url).path.rstrip("/").rsplit("/", 1)[-1]
    if not user_id.isnumeric():
        raise ValueError("JW session is not authenticated")
    _jw_user_id_cache[session] = user_id
    return user_id


async def fetch_jw_courses_json(session: RequestSession, semester_id: str) -> dict:
    user_id = await _get_jw_user_id(session=session)
    url = f"https://jw.ustc.edu.cn/for-std/lesson-search/semester/{semester_id}/search/{user_id}"
    headers = {
        "accept": "application/json",
        "x-requested-with": "XMLHttpRequest",
        "referer": f"https://jw.ustc.edu.cn/for-std/lesson-search/index/{user_id}",
    }

    async def fetch(page: int):
        result = await session.get_json(
            f"{url}?queryPage__={page}%2C200", headers=headers, timeout=60_000
        )
        info = FieldPage.model_validate(result.get("_page_"))
        rows = result.get("data")
        if (
            not isinstance(rows, list)
            or info.currentPage != page
            or info.rowsInPage != len(rows)
            or info.rowsPerPage != 200
            or info.totalRows is None
            or info.totalRows < 0
            or info.totalPages != (info.totalRows + 199) // 200
        ):
            raise ValueError("Invalid JW lesson-search pagination")
        return result

    first = await fetch(1)
    pages = await fetch_in_batches(
        fetch, range(2, first["_page_"]["totalPages"] + 1), 2, 0.2
    )
    rows = [row for page in [first, *pages] for row in page["data"]]
    total = first["_page_"]["totalRows"]
    if (
        any(page["_page_"]["totalRows"] != total for page in pages)
        or len(rows) != total
        or len({row["id"] for row in rows}) != total
    ):
        raise ValueError("JW lesson-search changed during pagination")
    # Preserve the complete-result contract used by the dictionary collector.
    return {
        "data": rows,
        "_page_": {
            "currentPage": 1,
            "rowsInPage": total,
            "rowsPerPage": total,
            "totalRows": total,
            "totalPages": int(bool(total)),
        },
    }


async def fetch_jw_semesters(session: RequestSession) -> list[tuple[str, str]]:
    user_id = await _get_jw_user_id(session)
    response = await session.get(
        f"https://jw.ustc.edu.cn/for-std/lesson-search/index/{user_id}"
    )
    options = BeautifulSoup(await response.text(), "html.parser").select(
        "select#semester option"
    )
    terms = [
        (str(option.get("value", "")), option.get_text(strip=True))
        for option in options
    ]
    if not terms or any(not id_.isdecimal() or not name for id_, name in terms):
        raise ValueError("JW returned no valid semester list")
    if len({id_ for id_, _ in terms}) != len(terms):
        raise ValueError("JW returned duplicate semester IDs")
    return terms


async def fetch_jw_schedule_table_json(
    session: RequestSession, lesson_ids: tuple[int, ...]
) -> dict:
    return await session.post_json(
        url=JW_SCHEDULE_TABLE_URL,
        data={"lessonIds": [str(lesson_id) for lesson_id in lesson_ids]},
        timeout=30_000,
        transient_retries=2,
    )


async def _fetch_schedule_chunks(
    session: RequestSession,
    contracts: ObservedContractCollector,
    semester_id: str,
    lesson_ids: list[int],
) -> list[JwWsScheduleTableDatumResponse]:
    if lesson_ids:
        contracts.require_contexts(JW_SCHEDULES, {f"semester={semester_id}"})

    async def collect_chunk(
        request: tuple[int, tuple[int, ...]],
    ) -> JwWsScheduleTableDatumResponse:
        chunk_index, chunk = request
        payload = await fetch_jw_schedule_table_json(session, chunk)
        contracts.observe_and_assert_compatible(
            JW_SCHEDULES,
            payload,
            JwWsScheduleTableDatumResponse,
            fetch_context=f"semester={semester_id};chunk={chunk_index}",
            coverage_context=f"semester={semester_id}",
        )
        response = JwWsScheduleTableDatumResponse.model_validate(payload)
        requested_ids = set(chunk)
        result = response.result
        if result is None or result.lessonList is None:
            raise ValueError(f"JW response has no lesson list for {semester_id}")
        returned_ids = [lesson.id for lesson in result.lessonList]
        if (
            len(returned_ids) != len(requested_ids)
            or set(returned_ids) != requested_ids
        ):
            raise ValueError(
                f"JW returned unexpected lesson IDs for {semester_id} "
                f"chunk {chunk_index}"
            )
        for rows in (result.scheduleList, result.scheduleGroupList):
            if rows is None or any(row.lessonId not in requested_ids for row in rows):
                raise ValueError(
                    f"JW schedule/group list is incomplete for {semester_id}"
                )
        return response

    return await fetch_in_batches(
        collect_chunk,
        enumerate(batched(lesson_ids, JW_SCHEDULE_CHUNK_SIZE, strict=False)),
        3,
        0,
    )


def _store_schedule(
    store: SQLiteModelStore,
    semester_id: str,
    previous: Iterable[SemesterFetch],
    chunks: list[JwWsScheduleTableDatumResponse],
    now: datetime,
) -> None:
    store.delete_fetches([item.id for item in previous])
    store.put_metadata(
        {
            expected_jw_chunks_key(semester_id): len(chunks),
            f"jw_schedule_fetched_at_{semester_id}": now.isoformat(),
        }
    )
    for chunk_index, response in enumerate(chunks):
        context = {"semester_id": semester_id, "chunk_index": chunk_index}
        store.store_fetched_response(
            JW_SCHEDULES,
            JW_SCHEDULE_TABLE_URL,
            response,
            method="POST",
            context=context,
            row_context=context,
        )


ROOM_TYPE_SOURCE = "jw_lesson_search_room_types"


def _parse_room_types(payload: dict) -> list[RoomType]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("JW lesson-search must return a data list")
    page = FieldPage.model_validate(payload.get("_page_"))
    if page.currentPage != 1 or page.totalRows != len(payload["data"]):
        raise ValueError("Incomplete JW lesson-search page for room types")
    room_types: dict[int, RoomType] = {}
    for lesson in payload["data"]:
        if not isinstance(lesson, dict) or "roomType" not in lesson:
            raise ValueError("JW lesson-search lesson has no roomType field")
        if lesson["roomType"] is None:
            continue
        room_type = RoomType.model_validate(lesson["roomType"])
        if (
            room_type.id is None
            or room_type.id <= 0
            or not (room_type.code or "").strip()
            or not (room_type.nameZh or "").strip()
        ):
            raise ValueError("JW room type has no valid ID, code or name")
        previous = room_types.get(room_type.id)
        if previous is not None and (
            previous.code,
            previous.nameZh,
            previous.nameEn,
        ) != (room_type.code, room_type.nameZh, room_type.nameEn):
            raise ValueError(f"Conflicting JW room type {room_type.id}")
        room_types[room_type.id] = room_type
    return list(room_types.values())


def _missing_room_type_semesters(store: SQLiteModelStore) -> dict[int, set[str]]:
    lessons = store.table("jw_ws_schedule_table_datum_result_lessonList")
    fetches = store.table("upstream_fetches")
    room_types = store.table("jw_room_types")
    scheduled_room_types = store.table(
        "jw_ws_schedule_table_datum_result_scheduleList_room_roomType"
    )
    room_type_id = lessons.c["roomTypeId"]
    known = select(room_types.c.id).where(room_types.c.id == room_type_id).exists()
    scheduled = (
        select(scheduled_room_types.c.id)
        .where(
            scheduled_room_types.c.id == room_type_id,
            func.trim(func.coalesce(scheduled_room_types.c.code, "")) != "",
            func.trim(func.coalesce(scheduled_room_types.c["nameZh"], "")) != "",
        )
        .exists()
    )
    rows = store.session.execute(
        select(room_type_id, fetches.c.context)
        .select_from(lessons.join(fetches, fetches.c.id == lessons.c.fetch_id))
        .where(room_type_id.is_not(None), ~known, ~scheduled)
        .distinct()
    )
    result: dict[int, set[str]] = {}
    for room_type_id, context in rows:
        values = dict(item.split("=", 1) for item in context.split("&"))
        result.setdefault(room_type_id, set()).add(values["semester_id"])
    return result


def _store_room_types(
    store: SQLiteModelStore, semester_id: str, room_types: list[RoomType]
) -> None:
    url = f"https://jw.ustc.edu.cn/for-std/lesson-search/semester/{semester_id}"
    fetch_id = store.record_fetch(
        source=ROOM_TYPE_SOURCE,
        method="GET",
        url=url,
        context={"semester_id": semester_id},
    )
    if not room_types:
        return
    table = store.table("jw_room_types")
    statement = sqlite_insert(table)
    store.session.execute(
        statement.on_conflict_do_update(
            index_elements=[table.c.id, table.c.semester_id],
            set_={
                key: statement.excluded[key]
                for key in ("code", "nameZh", "nameEn", "fetch_id")
            },
        ),
        [
            {
                "id": item.id,
                "semester_id": semester_id,
                "code": item.code,
                "nameZh": item.nameZh,
                "nameEn": item.nameEn,
                "fetch_id": fetch_id,
            }
            for item in room_types
        ],
    )


async def ensure_room_types(
    *,
    session: RequestSession,
    store: SQLiteModelStore,
    roster_room_types: Mapping[str, list[RoomType]] | None = None,
) -> None:
    """Update known room types from fetched rosters and resolve missing IDs."""
    if roster_room_types is None:
        store.delete_source_fetches(ROOM_TYPE_SOURCE)
        roster_room_types = {}
    elif roster_room_types:
        table = store.table("jw_room_types")
        known = {
            (term, id_): (code, name_zh, name_en)
            for term, id_, code, name_zh, name_en in store.session.execute(
                select(
                    table.c.semester_id,
                    table.c.id,
                    table.c.code,
                    table.c["nameZh"],
                    table.c["nameEn"],
                ).where(table.c.semester_id.in_(roster_room_types))
            )
        }
        for semester_id, room_types in roster_room_types.items():
            changed = [
                item
                for item in room_types
                if (key := (semester_id, item.id)) in known
                and known[key] != (item.code, item.nameZh, item.nameEn)
            ]
            if changed:
                _store_room_types(store, semester_id, changed)

    attempted: set[str] = set()
    while missing := _missing_room_type_semesters(store):
        candidates = set().union(*missing.values()) - attempted
        if not candidates:
            raise ValueError(f"Unresolved JW room types: {sorted(missing)}")
        semester_id = max(
            candidates,
            key=lambda sid: (
                sid in roster_room_types,
                sum(sid in ids for ids in missing.values()),
                int(sid),
            ),
        )
        attempted.add(semester_id)
        # The authenticated account path is deliberately not copied into public data.
        url = f"https://jw.ustc.edu.cn/for-std/lesson-search/semester/{semester_id}"
        context = {"semester_id": semester_id}
        try:
            room_types = roster_room_types.get(semester_id)
            if room_types is None:
                room_types = _parse_room_types(
                    await fetch_jw_courses_json(session, semester_id)
                )
        except UPSTREAM_UNAVAILABLE as error:
            message = unavailable_error(error)
            store.record_fetch(
                source=ROOM_TYPE_SOURCE,
                method="GET",
                url=url,
                context=context,
                ok=False,
                error=message,
            )
            continue
        store.delete_source_fetches(
            ROOM_TYPE_SOURCE, context=f"semester_id={semester_id}"
        )
        _store_room_types(store, semester_id, room_types)
    store.put_metadata({"jw_room_types_status": "complete"})


LOGGER = logging.getLogger(__name__)
COURSES = "jw_catalog_course_infos"
LESSONS = "jw_catalog_lesson_infos"


def _name(value):
    return (value or {}).get("nameZh") or (value or {}).get("name")


def _profile(course, lesson=None):
    """Use the existing profile vocabulary; never publish teacher/account objects."""
    source = lesson or course
    periods = source.get("requiredPeriodInfo") if lesson else course.get("periodInfo")
    profile = {
        "id": source["id"],
        "code": source["code"],
        "name": {"cn": course.get("nameZh"), "en": course.get("nameEn")},
        "desc": {"cn": course.get("introduction"), "en": course.get("introductionEn")},
        "credit": source.get("credits"),
        "hour": (periods or {}).get("total"),
        "dept": _name(
            source.get("openDepartment") if lesson else course.get("defaultOpenDepart")
        ),
        "courseType": _name(source.get("courseType")),
        "courseCategory": _name(source.get("courseCategory")),
        "courseClassify": _name(source.get("courseClassify")),
        "discipline": _name(course.get("disciplineType")),
        "grading": _name(course.get("scoreMarkStyle")),
        "examType": _name(
            source.get("examMode") if lesson else course.get("defaultExamMode")
        ),
        "lang": _name(source.get("teachLang")),
        "textbook": lesson.get("textbook")
        if lesson
        else course.get("designateTextbook"),
        "ref": course.get("referenceTextbook"),
        "sem": ";".join(
            {"SPRING": "春", "SUMMER": "夏", "AUTUMN": "秋", "WINTER": "冬"}.get(
                value, value
            )
            for value in course.get("seasons") or []
        ),
        "preq": lesson.get("preCourseText")
        if lesson
        else ";".join(
            item.get("nameZh") or item.get("code") or ""
            for item in course.get("defaultPreCourses") or []
        ),
        "valid": course.get("enabled", True),
        "syllabus": None,
        "textbooks": None,
        "lastTerm": _name(course.get("lastExecuteSemester")),
    }
    fields = (
        (
            "semester",
            "requiredPeriodInfo",
            "actualPeriods",
            "scheduleText",
            "scheduleStartWeek",
            "scheduleEndWeek",
            "planExamWeek",
            "reserveCount",
            "selectionInfo",
            "nonSelectiveInfo",
            "scheduleRemark",
            "introduction",
            "teachingMethod",
            "preCourses",
            "textbooks",
        )
        if lesson
        else (
            "periodInfo",
            "defaultPreCourses",
            "defaultOpenDepart",
            "mngtDepartment",
            "scoreMarkStyle",
            "seasons",
            "tags",
            "newType",
        )
    )
    profile["jw"] = {key: source[key] for key in fields if source.get(key) is not None}
    if lesson:
        profile["courseId"] = course["id"]
    return profile


def _write_profiles(
    store, table, rows, fetch_id, semester_id, *, replace_from: list[str] | None = None
):
    records = [
        {
            "id": row["id"],
            "code": row["code"],
            "payload_json": json.dumps(row, ensure_ascii=False, separators=(",", ":")),
            "semester_id": semester_id,
            "fetch_id": fetch_id,
            "courseId": row.get("courseId"),
        }
        for row in rows
    ]
    if not records:
        return
    profiles = store.table(table)
    statement = sqlite_insert(profiles)
    store.session.execute(
        statement.on_conflict_do_update(
            index_elements=[profiles.c.id],
            set_={
                key: statement.excluded[key]
                for key in (
                    "code",
                    "payload_json",
                    "semester_id",
                    "fetch_id",
                    "courseId",
                )
            },
            where=(
                profiles.c.semester_id.in_([literal(term) for term in replace_from])
                if replace_from is not None
                else None
            ),
        ),
        records,
    )


def _register_profile_tables(store: SQLiteModelStore) -> None:
    for table in (COURSES, LESSONS):
        store.register_table(
            table,
            Column("id", Integer, primary_key=True, nullable=True),
            Column("code", Text, nullable=False),
            Column("courseId", Integer),
            Column("payload_json", Text, nullable=False),
            Column("semester_id", Text, nullable=False),
            Column(
                "fetch_id",
                Integer,
                ForeignKey("upstream_fetches.id", ondelete="CASCADE"),
                nullable=False,
            ),
        )


@dataclass(frozen=True, slots=True)
class _SemesterRequest:
    id: str
    name: str
    profiles_due: bool
    schedule_due: bool


@dataclass(frozen=True, slots=True)
class _SemesterResult:
    request: _SemesterRequest
    ended: bool = False
    room_types: list[RoomType] | None = None
    courses: list[dict[str, Any]] | None = None
    lessons: list[dict[str, Any]] | None = None
    chunks: list[JwWsScheduleTableDatumResponse] | None = None
    roster_error: str | None = None
    schedule_error: str | None = None


def _expected_chunk_count(metadata: Mapping[str, str], term: str) -> int | None:
    value = metadata.get(expected_jw_chunks_key(term))
    return int(value) if value is not None and value.isdecimal() else None


def _ended_by_name(name: str, now: datetime) -> bool:
    return name[:4].isdecimal() and int(name[:4]) < now.year


def _schedule_complete(
    metadata: Mapping[str, str], term: str, receipts: list[SemesterFetch]
) -> bool:
    expected = _expected_chunk_count(metadata, term)
    return expected is not None and complete_jw_chunks(receipts, expected)


def _schedule_fresh(
    metadata: Mapping[str, str], term: str, receipts: list[SemesterFetch], now: datetime
) -> bool:
    if not _schedule_complete(metadata, term, receipts):
        return False
    if receipts:
        return all(item.is_fresh(now) for item in receipts)
    timestamp = metadata.get(f"jw_schedule_fetched_at_{term}")
    return timestamp is not None and within_cache_age(timestamp, now)


def _lesson_ids_for_term(rows: list[dict[str, Any]], term: str) -> list[int]:
    ids = []
    for row in rows:
        lesson_id = row.get("id")
        if type(lesson_id) is not int or lesson_id <= 0:
            raise ValueError("JW returned an invalid lesson ID")
        if (row.get("semester") or {}).get("id") != int(term):
            raise ValueError("JW lesson belongs to a different semester")
        ids.append(lesson_id)
    if len(ids) != len(set(ids)):
        raise ValueError("JW returned duplicate lesson IDs")
    return sorted(ids)


def _profiles(
    rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    courses = {}
    lessons = []
    for row in rows:
        course = row["course"]
        if (
            type(course.get("id")) is not int
            or course["id"] <= 0
            or any(
                not isinstance(item.get("code"), str) or not item["code"].strip()
                for item in (row, course)
            )
        ):
            raise ValueError("JW returned an invalid lesson/course identity")
        courses[course["id"]] = _profile(course)
        lessons.append(_profile(course, row))
    return list(courses.values()), lessons


async def _collect_semester(
    session: RequestSession,
    contracts: ObservedContractCollector,
    request: _SemesterRequest,
    now: datetime,
) -> _SemesterResult:
    try:
        roster = await fetch_jw_courses_json(session, request.id)
    except UPSTREAM_UNAVAILABLE as error:
        return _SemesterResult(request, roster_error=unavailable_error(error))
    rows = roster["data"]
    lesson_ids = _lesson_ids_for_term(rows, request.id)
    end = rows[0]["semester"].get("endDate") if rows else None
    ended = end < now.date().isoformat() if end else _ended_by_name(request.name, now)
    courses, lessons = _profiles(rows) if request.profiles_due else (None, None)
    room_types = _parse_room_types(roster)
    chunks = None
    schedule_error = None
    if request.schedule_due:
        try:
            chunks = await _fetch_schedule_chunks(
                session, contracts, request.id, lesson_ids
            )
        except UPSTREAM_UNAVAILABLE as error:
            schedule_error = unavailable_error(error)
    return _SemesterResult(
        request,
        ended=ended,
        room_types=room_types,
        courses=courses,
        lessons=lessons,
        chunks=chunks,
        schedule_error=schedule_error,
    )


def _store_profiles(
    store: SQLiteModelStore,
    result: _SemesterResult,
    now: datetime,
    replace_from: list[str],
) -> None:
    term = result.request.id
    store.delete_source_fetches(LESSONS, context=f"semester_id={term}")
    fetch_id = store.record_fetch(
        source=LESSONS,
        method="GET",
        url=f"https://jw.ustc.edu.cn/for-std/lesson-search/semester/{term}",
        context={"semester_id": term},
    )
    _write_profiles(
        store, COURSES, result.courses or [], fetch_id, term, replace_from=replace_from
    )
    _write_profiles(store, LESSONS, result.lessons or [], fetch_id, term)
    store.put_metadata(
        {
            f"jw_catalog_semester_{term}": json.dumps(
                {
                    "fetched_at": now.isoformat(),
                    "ended": result.ended,
                    "name": result.request.name,
                }
            )
        }
    )
    LOGGER.info(
        "JW %s: %s lessons, %s courses",
        result.request.name,
        len(result.lessons or []),
        len(result.courses or []),
    )


async def refresh_jw(
    session: RequestSession,
    store: SQLiteModelStore,
    *,
    verify_upstream_contract: bool = False,
    contracts: ObservedContractCollector | None = None,
) -> None:
    contracts = contracts or ObservedContractCollector()
    _register_profile_tables(store)
    store.register_response_model(
        table_name=JW_SCHEDULES, response_model=JwWsScheduleTableDatumResponse
    )
    now = datetime.now(UTC)
    terms = (await fetch_jw_semesters(session))[::-1]
    term_ids = [term for term, _ in terms]
    oldest_positions = {term: index for index, term in enumerate(term_ids, 1)}
    previous = semester_fetches(store, JW_SCHEDULES)
    metadata = read_metadata(store, "jw_catalog_semester_", "jw_schedule_")
    requests = []
    for term, name in terms:
        profile = json.loads(metadata.get(f"jw_catalog_semester_{term}", "{}"))
        last_profile = profile.get("fetched_at")
        ended = profile.get("ended", _ended_by_name(name, now))
        profiles_due = not last_profile or (
            last_profile[:10] != now.date().isoformat()
            and (
                not ended
                or refresh_due(f"jw_catalog_semester_{term}", last_profile, now)
            )
        )
        schedule_due = (
            verify_upstream_contract
            or not ended
            or not _schedule_fresh(metadata, term, previous.get(term, []), now)
        )
        if profiles_due or schedule_due:
            requests.append(_SemesterRequest(term, name, profiles_due, schedule_due))

    LOGGER.info(
        "JW discovered %s semesters; refreshing %s timetables and %s profile sets",
        len(terms),
        sum(request.schedule_due for request in requests),
        sum(request.profiles_due for request in requests),
    )

    async def collect(request: _SemesterRequest) -> _SemesterResult:
        return await _collect_semester(session, contracts, request, now)

    schedule_failed = set()
    schedule_refreshed = set()
    profiles_failed = set()
    room_types = {}
    for batch in batched(requests, 3, strict=False):
        results = await fetch_in_batches(collect, batch, 3, 0)
        for result in results:
            term = result.request.id
            if result.roster_error is not None and result.request.profiles_due:
                profiles_failed.add(term)
                LOGGER.warning(
                    "JW profiles unavailable for semester %s: %s",
                    term,
                    result.roster_error,
                )
            if result.courses is not None:
                _store_profiles(store, result, now, term_ids[: oldest_positions[term]])
            if result.room_types is not None:
                room_types[term] = result.room_types

            problem = result.roster_error or result.schedule_error
            receipts = previous.get(term, [])
            if problem is not None and result.request.schedule_due:
                schedule_failed.add(term)
                if not _schedule_complete(metadata, term, receipts):
                    store.delete_fetches([receipt.id for receipt in receipts])
                    store.record_fetch(
                        source=JW_SCHEDULES,
                        method="POST",
                        url=JW_SCHEDULE_TABLE_URL,
                        context={"semester_id": term},
                        ok=False,
                        error=problem,
                    )
                LOGGER.warning(
                    "JW schedule unavailable for semester %s: %s", term, problem
                )
            if result.chunks is not None:
                _store_schedule(store, term, receipts, result.chunks, now)
                schedule_refreshed.add(term)

    await ensure_room_types(session=session, store=store, roster_room_types=room_types)
    store.put_metadata(
        {
            "jw_catalog_updated_at": now.isoformat(),
            "jw_catalog_semester_count": len(terms),
            "jw_catalog_failed_semesters": semester_id_list(profiles_failed),
            "jw_schedule_chunk_size": JW_SCHEDULE_CHUNK_SIZE,
            "jw_schedule_min_semester_id": 1,
            "jw_schedule_selected_semester_count": len(terms),
            "jw_schedule_skipped_legacy_semester_count": 0,
            "jw_schedule_refreshed_semester_ids": semester_id_list(schedule_refreshed),
            "jw_schedule_failed_semester_ids": semester_id_list(schedule_failed),
        }
    )
