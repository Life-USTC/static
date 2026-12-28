"""Collect the Catalog semester roster, departments and exams."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select

from src.batch import fetch_in_batches
from src.curriculum import (
    UPSTREAM_UNAVAILABLE,
    completed_fetch,
    refresh_due,
    semester_fetches,
    semester_id_list,
    unavailable_error,
)
from src.http import RequestSession
from src.models.api.catalog_api_teach_department_college_tree import (
    DepartmentCollegeTreeResponse,
)
from src.models.api.catalog_api_teach_exam_list import TeachExamListResponse
from src.models.api.catalog_api_teach_lesson_list_for_teach import (
    TeachLessonListResponse,
)
from src.models.api.catalog_api_teach_semester_list import TeachSemesterListResponse
from src.models.semester import Semester
from src.observed_contracts import ObservedContractCollector
from src.platforms.catalog.api import (
    fetch_courses_json,
    fetch_departments_json,
    fetch_exams_json,
    fetch_semesters_json,
    parse_semesters,
)
from src.school_core import resource_url
from src.sqlite_store import SQLiteModelStore
from src.upstream_contracts import (
    CATALOG_DEPARTMENTS,
    CATALOG_EXAMS,
    CATALOG_LESSONS,
    CATALOG_SEMESTERS,
    CURRICULUM_UPSTREAM_RESPONSE_MODELS,
)

LOGGER = logging.getLogger(__name__)
# Allow time for the upstream gateway to return its own timeout response.
CATALOG_EXAM_TIMEOUT_MS = 120_000
CATALOG_FETCH_CONCURRENCY = 3
# Historical receipts can expire together. Space starts even when old terms
# return empty lists immediately, while allowing slow responses to overlap.
SEMESTER_REQUEST_INTERVAL_SECONDS = 4
CATALOG_COURSE_TABLE = f"{CATALOG_LESSONS}_course"


def _course_ids_by_code_from_response(
    response: TeachLessonListResponse,
    *,
    previous_course_ids_by_code: dict[str, int] | None = None,
) -> dict[str, int]:
    lessons = response.root
    if lessons is None:
        raise ValueError("Catalog lesson response must be a list")

    lesson_ids: set[int] = set()
    course_ids_by_code: dict[str, int] = {}
    course_codes_by_id: dict[int, str] = {}
    for position, lesson in enumerate(lessons):
        if lesson.id is None or lesson.id <= 0:
            raise ValueError(f"Catalog lesson at position {position} has no valid id")
        if lesson.id in lesson_ids:
            raise ValueError(f"Duplicate catalog lesson id {lesson.id}")
        lesson_ids.add(lesson.id)

        course = lesson.course
        if course is None or course.id is None or course.id <= 0:
            raise ValueError(f"Catalog lesson {lesson.id} has no valid course")
        code = (course.code or "").strip()
        if not code:
            raise ValueError(f"Catalog lesson {lesson.id} has no valid course code")
        if not (course.cn or "").strip():
            raise ValueError(f"Catalog lesson {lesson.id} has no valid course name")

        existing_id = course_ids_by_code.get(code)
        if existing_id is not None and existing_id != course.id:
            raise ValueError(
                f"Catalog course code {code} maps to both {existing_id} and {course.id}"
            )
        existing_code = course_codes_by_id.get(course.id)
        if existing_code is not None and existing_code != code:
            raise ValueError(
                f"Catalog course id {course.id} maps to both {existing_code} and {code}"
            )
        course_ids_by_code[code] = course.id
        course_codes_by_id[course.id] = code

    for code, course_id in course_ids_by_code.items():
        previous_id = (previous_course_ids_by_code or {}).get(code)
        if previous_id is not None and previous_id != course_id:
            raise ValueError(
                f"Catalog course code {code} changed id from "
                f"{previous_id} to {course_id}"
            )

    return course_ids_by_code


def _stored_course_ids_by_code(store: SQLiteModelStore) -> dict[str, int]:
    lessons = store.table(CATALOG_LESSONS)
    courses = store.table(CATALOG_COURSE_TABLE)
    course_count = func.count(courses.c.store_id)
    invalid_lesson = store.session.execute(
        select(lessons.c.store_id, lessons.c.id, course_count)
        .outerjoin(courses, courses.c.parent_store_id == lessons.c.store_id)
        .group_by(lessons.c.store_id, lessons.c.id)
        .having(or_(lessons.c.id.is_(None), lessons.c.id <= 0, course_count != 1))
        .limit(1)
    ).first()
    if invalid_lesson is not None:
        store_id, lesson_id, count = invalid_lesson
        raise ValueError(
            "Stored catalog lesson "
            f"{lesson_id!r} (store_id={store_id}) has {count} courses"
        )

    duplicates = func.count()
    duplicate_lesson = store.session.execute(
        select(lessons.c.id, duplicates)
        .group_by(lessons.c.id)
        .having(duplicates != 1)
        .limit(1)
    ).first()
    if duplicate_lesson is not None:
        lesson_id, count = duplicate_lesson
        raise ValueError(f"Stored catalog lesson id {lesson_id} occurs {count} times")

    rows = store.session.execute(
        select(courses.c.id, courses.c.code, courses.c.cn)
        .select_from(lessons)
        .join(courses, courses.c.parent_store_id == lessons.c.store_id)
    )
    course_ids_by_code: dict[str, int] = {}
    course_codes_by_id: dict[int, str] = {}
    for course_id, raw_code, raw_cn in rows:
        code = (raw_code or "").strip()
        valid_name = bool((raw_cn or "").strip())
        if course_id is None or course_id <= 0 or not code or not valid_name:
            raise ValueError(
                f"Stored catalog course has invalid id/code/name: {course_id!r}"
            )
        existing_id = course_ids_by_code.get(code)
        if existing_id is not None and existing_id != course_id:
            raise ValueError(
                f"Stored catalog course code {code} maps to both "
                f"{existing_id} and {course_id}"
            )
        existing_code = course_codes_by_id.get(course_id)
        if existing_code is not None and existing_code != code:
            raise ValueError(
                f"Stored catalog course id {course_id} maps to both "
                f"{existing_code} and {code}"
            )
        course_ids_by_code[code] = course_id
        course_codes_by_id[course_id] = code

    return course_ids_by_code


def _semester_has_ended(semester: Semester, now_timestamp: float) -> bool:
    return 0 < semester.endDate < now_timestamp


def _cached_semester_ids(
    store: SQLiteModelStore, source: str, now: datetime
) -> set[str]:
    return {
        term
        for term, receipts in semester_fetches(store, source).items()
        if completed_fetch(receipts) and receipts[0].has_valid_timestamp(now)
    }


def _semesters_to_refresh(
    semesters: list[Semester],
    *,
    cached_semester_ids: set[str],
    fetched_at: Mapping[str, str] | None = None,
    now_timestamp: float,
    now: datetime | None = None,
    verify_upstream_contract: bool,
) -> list[Semester]:
    if verify_upstream_contract:
        return semesters
    current = now or datetime.fromtimestamp(now_timestamp, UTC)
    active = [
        semester
        for semester in semesters
        if not _semester_has_ended(semester, now_timestamp)
        and semester.startDate <= now_timestamp
    ]
    future = sorted(
        (semester for semester in semesters if semester.startDate > now_timestamp),
        key=lambda semester: (semester.startDate, semester.id),
    )
    daily_ids = {semester.id for semester in active}
    daily_ids.update(semester.id for semester in future[: max(0, 2 - len(daily_ids))])
    fetched_at = fetched_at or {}
    return [
        semester
        for semester in semesters
        if (
            semester.id not in cached_semester_ids
            or (
                not _semester_has_ended(semester, now_timestamp)
                and refresh_due(
                    fetched_at.get(semester.id),
                    current,
                    timedelta(days=1 if semester.id in daily_ids else 7),
                )
            )
        )
    ]


def _completed_fetch_times(store: SQLiteModelStore, source: str) -> dict[str, str]:
    return {
        term: receipts[0].fetched_at
        for term, receipts in semester_fetches(store, source).items()
        if completed_fetch(receipts)
    }


def _register_catalog_tables(store: SQLiteModelStore) -> None:
    for name in (
        CATALOG_SEMESTERS,
        CATALOG_DEPARTMENTS,
        CATALOG_LESSONS,
        CATALOG_EXAMS,
    ):
        store.register_response_model(
            table_name=name, response_model=CURRICULUM_UPSTREAM_RESPONSE_MODELS[name]
        )


async def _store_catalog_semesters(
    session: RequestSession,
    store: SQLiteModelStore,
    contracts: ObservedContractCollector,
) -> tuple[TeachSemesterListResponse, list[Semester]]:
    payload = await fetch_semesters_json(session=session)
    contracts.observe_and_assert_compatible(
        CATALOG_SEMESTERS, payload, TeachSemesterListResponse, fetch_context="request"
    )
    response = TeachSemesterListResponse.model_validate(payload)
    if not response.root:
        raise ValueError("Catalog semester response must be a nonempty list")
    ids = [semester.id for semester in response.root]
    if any(semester_id is None or semester_id <= 0 for semester_id in ids) or len(
        ids
    ) != len(set(ids)):
        raise ValueError("Catalog semester response has invalid or duplicate IDs")
    semesters = parse_semesters(payload)
    url = await resource_url("catalog.semesters")
    store.delete_source_fetches(CATALOG_SEMESTERS)
    count = store.store_fetched_response(CATALOG_SEMESTERS, url, response)
    store.put_metadata({"catalog_teach_semester_list_count": count})
    return response, semesters


async def _store_catalog_departments(
    session: RequestSession,
    store: SQLiteModelStore,
    contracts: ObservedContractCollector,
) -> None:
    payload = await fetch_departments_json(session=session)
    contracts.observe_and_assert_compatible(
        CATALOG_DEPARTMENTS,
        payload,
        DepartmentCollegeTreeResponse,
        fetch_context="request",
    )
    response = DepartmentCollegeTreeResponse.model_validate(payload)
    url = await resource_url("catalog.departments")
    store.delete_source_fetches(CATALOG_DEPARTMENTS)
    count = store.store_fetched_response(CATALOG_DEPARTMENTS, url, response)
    store.put_metadata({"catalog_teach_department_college_tree_count": count})


async def _store_catalog_exams(
    *,
    session: RequestSession,
    store: SQLiteModelStore,
    contracts: ObservedContractCollector,
    semester_id: str,
    transient_retries: int = 0,
) -> None:
    url = await resource_url("catalog.exams", {"semester": semester_id})
    context = {"semester_id": semester_id}
    try:
        payload = await fetch_exams_json(
            session=session,
            semester_id=semester_id,
            timeout=CATALOG_EXAM_TIMEOUT_MS,
            transient_retries=transient_retries,
        )
    except UPSTREAM_UNAVAILABLE as error:
        message = unavailable_error(error)
        store.delete_source_fetches(CATALOG_EXAMS, context=f"semester_id={semester_id}")
        store.record_fetch(
            source=CATALOG_EXAMS,
            method="GET",
            url=url,
            context=context,
            ok=False,
            error=message,
        )
        LOGGER.warning(
            "Catalog exams unavailable for semester %s: %s", semester_id, message
        )
        return
    contracts.observe_and_assert_compatible(
        CATALOG_EXAMS,
        payload,
        TeachExamListResponse,
        fetch_context=f"semester={semester_id}",
    )
    response = TeachExamListResponse.model_validate(payload)
    if response.root is None:
        raise ValueError("Catalog exam response must be a list")
    store.delete_source_fetches(CATALOG_EXAMS, context=f"semester_id={semester_id}")
    store.store_fetched_response(
        CATALOG_EXAMS, url, response, context=context, row_context=context
    )


async def _store_catalog_lessons(
    *,
    session: RequestSession,
    store: SQLiteModelStore,
    contracts: ObservedContractCollector,
    semester_id: str,
    previous_course_ids_by_code: dict[str, int],
    keep_previous: bool,
) -> bool:
    url = await resource_url("catalog.lessons", {"semester": semester_id})
    context = {"semester_id": semester_id}
    try:
        payload = await fetch_courses_json(session=session, semester_id=semester_id)
    except UPSTREAM_UNAVAILABLE as error:
        message = unavailable_error(error)
        if not keep_previous:
            store.delete_source_fetches(
                CATALOG_LESSONS, context=f"semester_id={semester_id}"
            )
            store.record_fetch(
                source=CATALOG_LESSONS,
                method="GET",
                url=url,
                context=context,
                ok=False,
                error=message,
            )
        LOGGER.warning(
            "Catalog lessons unavailable for semester %s: %s", semester_id, message
        )
        return False
    contracts.observe_and_assert_compatible(
        CATALOG_LESSONS,
        payload,
        TeachLessonListResponse,
        fetch_context=f"semester={semester_id}",
    )
    response = TeachLessonListResponse.model_validate(payload)
    _course_ids_by_code_from_response(
        response, previous_course_ids_by_code=previous_course_ids_by_code
    )
    store.delete_source_fetches(CATALOG_LESSONS, context=f"semester_id={semester_id}")
    count = store.store_fetched_response(
        CATALOG_LESSONS, url, response, context=context, row_context=context
    )
    LOGGER.info("Catalog stored %s lessons for semester %s", count, semester_id)
    return True


async def _collect_semesters[T](
    semesters: list[Semester],
    collect: Callable[[Semester], Awaitable[T]],
    *,
    description: str,
) -> list[T]:
    LOGGER.info("%s: %d semester(s)", description, len(semesters))
    return await fetch_in_batches(
        collect,
        semesters,
        CATALOG_FETCH_CONCURRENCY,
        SEMESTER_REQUEST_INTERVAL_SECONDS * CATALOG_FETCH_CONCURRENCY,
    )


async def refresh_catalog_curriculum(
    session: RequestSession,
    store: SQLiteModelStore,
    *,
    verify_upstream_contract: bool = False,
    contracts: ObservedContractCollector | None = None,
) -> TeachSemesterListResponse:
    _register_catalog_tables(store)
    contracts = contracts or ObservedContractCollector()
    contracts.require_contexts(CATALOG_SEMESTERS, {"request"})
    contracts.require_contexts(CATALOG_DEPARTMENTS, {"request"})
    previous_courses = _stored_course_ids_by_code(store)
    async with asyncio.TaskGroup() as requests:
        semester_request = requests.create_task(
            _store_catalog_semesters(session, store, contracts)
        )
        requests.create_task(_store_catalog_departments(session, store, contracts))
    response, semesters = semester_request.result()
    selected_ids = {semester.id for semester in semesters}
    contexts = {f"semester={term}" for term in selected_ids}
    contracts.require_contexts(CATALOG_LESSONS, contexts)
    contracts.require_contexts(CATALOG_EXAMS, contexts)

    old_lessons = semester_fetches(store, CATALOG_LESSONS)
    now = datetime.now(UTC)
    lesson_terms = _semesters_to_refresh(
        semesters,
        cached_semester_ids=_cached_semester_ids(store, CATALOG_LESSONS, now),
        fetched_at=_completed_fetch_times(store, CATALOG_LESSONS),
        now=now,
        now_timestamp=now.timestamp(),
        verify_upstream_contract=verify_upstream_contract,
    )
    exam_terms = _semesters_to_refresh(
        semesters,
        cached_semester_ids=_cached_semester_ids(store, CATALOG_EXAMS, now),
        fetched_at=_completed_fetch_times(store, CATALOG_EXAMS),
        now=now,
        now_timestamp=now.timestamp(),
        verify_upstream_contract=verify_upstream_contract,
    )

    async def collect_lessons(semester: Semester) -> bool:
        return await _store_catalog_lessons(
            session=session,
            store=store,
            contracts=contracts,
            semester_id=semester.id,
            previous_course_ids_by_code=previous_courses,
            keep_previous=completed_fetch(old_lessons.get(semester.id, ())),
        )

    # Give previously unavailable terms one extra attempt during incremental
    # recovery. Never double the time budget of a cold or bulk refresh.
    retry_exams = (
        {
            term
            for term, receipts in semester_fetches(store, CATALOG_EXAMS).items()
            if any(not receipt.ok for receipt in receipts)
        }
        if len(exam_terms) <= 2 * CATALOG_FETCH_CONCURRENCY
        else set()
    )

    async def collect_exams(semester: Semester) -> None:
        await _store_catalog_exams(
            session=session,
            store=store,
            contracts=contracts,
            semester_id=semester.id,
            transient_retries=int(semester.id in retry_exams),
        )

    lesson_results = await _collect_semesters(
        lesson_terms, collect_lessons, description="Catalog lessons"
    )
    await _collect_semesters(exam_terms, collect_exams, description="Catalog exams")
    _stored_course_ids_by_code(store)
    refreshed = {
        semester.id
        for semester, ok in zip(lesson_terms, lesson_results, strict=True)
        if ok
    }
    failed = {
        semester.id
        for semester, ok in zip(lesson_terms, lesson_results, strict=True)
        if not ok
    }
    cached = selected_ids - {semester.id for semester in lesson_terms}
    refreshed_exams = {semester.id for semester in exam_terms}
    store.put_metadata(
        {
            "curriculum_mode": "contract_verification"
            if verify_upstream_contract
            else "incremental"
            if old_lessons
            else "all",
            "curriculum_cache_source": "previous_artifact" if old_lessons else "none",
            "discovered_semester_count": len(semesters),
            "selected_semester_count": len(semesters),
            "selected_semester_ids": semester_id_list(selected_ids),
            "refreshed_semester_count": len(refreshed),
            "refreshed_semester_ids": semester_id_list(refreshed),
            "cached_ended_semester_count": len(cached),
            "cached_ended_semester_ids": semester_id_list(cached),
            "ended_semester_cache_max_age_seconds": "unlimited",
            "catalog_lesson_min_semester_id": 1,
            "catalog_lesson_refreshed_semester_ids": semester_id_list(refreshed),
            "catalog_lesson_failed_semester_ids": semester_id_list(failed),
            "catalog_lesson_skipped_legacy_semester_count": 0,
            "catalog_lesson_skipped_legacy_semester_ids": "",
            "catalog_exam_min_semester_id": 1,
            "catalog_exam_selected_semester_count": len(semesters),
            "catalog_exam_skipped_legacy_semester_count": 0,
            "catalog_exam_skipped_legacy_semester_ids": "",
            "catalog_exam_refreshed_semester_ids": semester_id_list(refreshed_exams),
            "catalog_exam_cached_semester_ids": semester_id_list(
                selected_ids - refreshed_exams
            ),
        }
    )
    return response
