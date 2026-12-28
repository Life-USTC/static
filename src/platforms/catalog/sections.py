"""Collect public teaching profiles keyed by semester and section code."""

import asyncio
import hashlib
import json
import logging
from collections import defaultdict
from collections.abc import Collection
from datetime import UTC, date, datetime, timedelta
from itertools import batched
from typing import NamedTuple
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import Index, func, literal, null, select

from src.batch import fetch_in_batches
from src.http import RequestSession
from src.models.api.catalog_api_teach_lesson_infos import TeachLessonInfosResponse
from src.models.api.catalog_api_teach_lesson_list_for_teach import (
    TeachLessonListResponse,
)
from src.models.api.catalog_api_teach_semester_list import TeachSemesterListResponse
from src.school_core import request_json, resource_url, source_url
from src.sqlite_store import SQLiteModelStore
from src.upstream_contracts import CATALOG_LESSON_INFOS, CATALOG_LESSONS

CATALOG_PUBLIC_SEMESTERS = "catalog_teach_public_semester_list"
CATALOG_PUBLIC_LESSONS = "catalog_teach_public_lesson_list_for_teach"

BATCH_SIZE = 100
MAX_PROFILE_REQUESTS = 3
REQUEST_INTERVAL_SECONDS = 0.2
MISSING_PROBE_LIMIT = 6
ACTIVE_REFRESH_AGE = timedelta(hours=12)
RECENT_TERM_REFRESH_AGE = timedelta(days=7)
# Both the index and the profile POST are read-only. Retry a transient failure
# once without replaying the whole semester or retrying invalid source data.
OPTIONS = {"timeout": 60_000, "transient_retries": 1}
HISTORIC_NOT_FOUND = {404, 410}
TIME_ZONE = ZoneInfo("Asia/Shanghai")
LOGGER = logging.getLogger(__name__)
SOURCES = {
    CATALOG_PUBLIC_SEMESTERS: (TeachSemesterListResponse, "GET"),
    CATALOG_PUBLIC_LESSONS: (TeachLessonListResponse, "GET"),
    CATALOG_LESSON_INFOS: (TeachLessonInfosResponse, "POST"),
}
PROFILE_INDEXES = {
    "catalog_lesson_infos_semester_code": (True, ("semester_id", "code")),
    "catalog_lesson_infos_course_semester": (False, ("courseId", "semester_id")),
}


class LessonIdentity(NamedTuple):
    id: int
    course_id: int | None


class LessonIndexMismatchError(ValueError):
    """The profile endpoint did not corroborate the selected index."""


def _time(value, now):
    try:
        observed = datetime.fromisoformat(value)
        return observed if observed.tzinfo and observed <= now else None
    except (TypeError, ValueError):
        return None


def _index(rows):
    result = {}
    for code, lesson, course in rows:
        if not code or code != code.strip() or lesson is None or lesson <= 0:
            raise ValueError(
                "The semester lesson index has an invalid lesson code or ID"
            )
        identity = LessonIdentity(lesson, course if course and course > 0 else None)
        if result.setdefault(code, identity) != identity:
            raise ValueError(f"Conflicting semester lesson index rows for {code!r}")
    return result


def _stored_indexes(store: SQLiteModelStore, source: str):
    if not store.has_table(source):
        return {}, set()
    lessons = store.table(source)
    if "semester_id" not in lessons.c:
        return {}, set()
    course_name = source + "_course"
    lesson_columns = (lessons.c.semester_id, lessons.c.code, lessons.c.id)
    if store.has_table(course_name):
        courses = store.table(course_name)
        rows = select(*lesson_columns, courses.c.id).outerjoin(
            courses, courses.c.parent_store_id == lessons.c.store_id
        )
    else:
        rows = select(*lesson_columns, null())

    db = store.session
    grouped = defaultdict(list)
    for term, code, lesson, course_id in db.execute(rows):
        if term:
            grouped[int(term)].append((code, lesson, course_id))
    indexes = {term: _index(rows) for term, rows in grouped.items()}
    if source != CATALOG_LESSONS:
        return indexes, set()

    lesson_source = source_url("catalog.lessonSourcePrefix")
    fetches = store.table("upstream_fetches")
    origins = (
        select(
            fetches.c.id,
            fetches.c.context,
            fetches.c.method,
            fetches.c.url,
            fetches.c.ok,
        )
        .where(fetches.c.source == source)
        .group_by(fetches.c.context)
        .having(func.count() == 1)
        .cte("receipts")
    )
    receipts = db.execute(
        select(lessons.c.semester_id, func.count())
        .join(origins, origins.c.id == lessons.c.fetch_id)
        .where(
            origins.c.context == literal("semester_id=") + lessons.c.semester_id,
            origins.c.url == literal(f"{lesson_source}/") + lessons.c.semester_id,
            origins.c.method == "GET",
            origins.c.ok == 1,
        )
        .group_by(lessons.c.semester_id)
        .having(func.count(origins.c.id.distinct()) == 1)
    )
    verified = set()
    for semester, count in receipts:
        term = int(semester)
        lessons = indexes[term]
        if (
            len(grouped[term]) == count == len(lessons)
            and len({item.id for item in lessons.values()}) == count
            and all(item.course_id is not None for item in lessons.values())
        ):
            verified.add(term)
    return indexes, verified


def _replace(store, source, response, url, term=None):
    model, method = SOURCES[source]
    context = {"semester_id": str(term)} if term is not None else None
    context_key = f"semester_id={term}" if context else None
    fetches = store.table("upstream_fetches")
    rows = store.session.execute(
        select(fetches.c.id, fetches.c.ok).where(
            fetches.c.source == source, fetches.c.context.is_(context_key)
        ),
    ).all()
    if (
        response is None
        and source == CATALOG_PUBLIC_LESSONS
        and any(ok for _, ok in rows)
    ):
        return  # Keep the last successful public roster when history is unavailable.
    store.register_response_model(table_name=source, response_model=model)
    store.delete_fetches([id_ for id_, _ in rows])
    if response is None:
        store.record_fetch(
            source=source,
            method=method,
            url=url,
            context=context,
            ok=False,
            error="Public history unavailable",
        )
    else:
        store.store_fetched_response(
            source, url, response, method=method, context=context, row_context=context
        )


async def _get(session, operation, args=None):
    await asyncio.sleep(REQUEST_INTERVAL_SECONDS)
    return await request_json(session, operation, args, **OPTIONS)


async def _profile_batch(session, term, codes, lessons):
    await asyncio.sleep(REQUEST_INTERVAL_SECONDS)
    payload = await request_json(
        session, "catalog.lessonProfiles", {"codes": codes, "semester": term}, **OPTIONS
    )
    result = {}
    for row in TeachLessonInfosResponse.model_validate(payload).root:
        if row.code not in codes or row.code in result:
            raise LessonIndexMismatchError(
                f"Unexpected or repeated lesson profile code {row.code!r}"
            )
        expected = lessons[row.code]
        if row.id != expected.id or expected.course_id not in (None, row.course_id):
            raise LessonIndexMismatchError(
                f"Profile identity differs from the lesson index: {row.code!r}"
            )
        result[row.code] = row
    return result


async def _profile_batches(session, term, lessons, allow_absence):
    batches = batched(sorted(lessons), BATCH_SIZE, strict=False)

    async def fetch(batch):
        return batch, await _profile_batch(session, term, list(batch), lessons)

    # Fetch the first batch on its own so historical 404s never fan out.
    if first := next(batches, ()):
        try:
            yield await fetch(first)
        except httpx.HTTPStatusError as error:
            if (
                not allow_absence
                or error.response.status_code not in HISTORIC_NOT_FOUND
            ):
                raise
            try:
                await fetch(first[:1])
            except httpx.HTTPStatusError as retry:
                if retry.response.status_code in HISTORIC_NOT_FOUND:
                    yield first, None
                    return
                raise
            raise error
    for result in await fetch_in_batches(
        fetch,
        batches,
        MAX_PROFILE_REQUESTS,
        MAX_PROFILE_REQUESTS * REQUEST_INTERVAL_SECONDS,
    ):
        yield result


async def _profiles(session, term, lessons, *, allow_absence=False, complete=False):
    records, absent = {}, []
    budget = MISSING_PROBE_LIMIT
    async for codes, part in _profile_batches(session, term, lessons, allow_absence):
        if part is None:
            return None, []
        missing = [code for code in codes if code not in part]
        if missing and complete:
            raise LessonIndexMismatchError(
                f"Lesson profiles omitted curriculum index codes for {term}"
            )
        if missing:
            part.update(await _profile_batch(session, term, missing, lessons))
            missing = [code for code in missing if code not in part]
            budget -= len(missing)
            if budget < 0:
                raise ValueError(f"Incomplete lesson profile batch for semester {term}")
            for code in missing:
                if len(codes) > 1:
                    part.update(await _profile_batch(session, term, [code], lessons))
                if code not in part:
                    absent.append(code)
        records.update(part)
    if lessons and not records:
        raise ValueError(f"Public lesson profiles were empty for semester {term}")
    return TeachLessonInfosResponse([records[code] for code in sorted(records)]), absent


async def _public_index(session, term, cached, ended):
    async def read(allow_absence):
        try:
            response = TeachLessonListResponse.model_validate(
                await _get(session, "catalog.lessons", {"semester": str(term)})
            )
        except httpx.HTTPStatusError as error:
            if allow_absence and error.response.status_code in HISTORIC_NOT_FOUND:
                return None
            raise
        if not response.root:
            if allow_absence:
                return None
            raise ValueError(f"Public lesson list for semester {term} was empty")
        return response, _index(
            (row.code, row.id, row.course.id if row.course else None)
            for row in response.root
        )

    result = await read(ended) or await read(ended)
    if result is None:
        return None, cached
    response, lessons = result
    if len(lessons) * 100 < len(cached) * 95:
        _, confirmed = await read(False)
        removed = sorted(cached.keys() - lessons.keys())
        controls = sorted({removed[0], removed[-1]})
        if confirmed != lessons or await _profile_batch(
            session, term, controls, cached
        ):
            raise ValueError(
                f"Public lesson index for {term} shrank without corroboration"
            )
    return response, lessons


def _signature(lessons):
    # Keep the existing persisted signature compatible across code upgrades.
    digest = hashlib.sha256()
    for code, identity in sorted(lessons.items()):
        digest.update(
            json.dumps(
                [code, identity.id, identity.course_id], ensure_ascii=False
            ).encode()
        )
    return digest.hexdigest()


async def _refresh_term(
    session,
    store,
    term,
    cached,
    now,
    *,
    explicit,
    public_cached,
    curriculum,
    refresh_interval: timedelta | None = None,
):
    key = f"catalog_semester_details_{term.id}"
    metadata_table = store.table("metadata")
    value = store.session.scalar(
        select(metadata_table.c.value).where(metadata_table.c.key == key)
    )
    previous = json.loads(value) if value is not None else {}
    metadata = dict(previous)
    if curriculum is not None:
        metadata["curriculum_signature"] = curriculum
    today = now.astimezone(TIME_ZONE).date()
    days_since_end = today - date.fromisoformat(term.end)
    ended = days_since_end > timedelta() and term.isLast is not True
    unavailable = previous.get("lesson_index_source") in ("cached", "unavailable")
    checked = _time(previous.get("lesson_index_checked_at"), now)
    recheck = bool(previous) and (
        checked is None or (unavailable and now - checked >= RECENT_TERM_REFRESH_AGE)
    )
    cached_signature = _signature(cached)
    if public_cached and curriculum not in (
        None,
        cached_signature,
        previous.get("curriculum_signature"),
    ):
        recheck = True
    use_archive = (
        ended
        and not explicit
        and not public_cached
        and curriculum is not None
        and not recheck
        and not unavailable
    )
    max_age = None
    if not ended:
        max_age = refresh_interval or (
            ACTIVE_REFRESH_AGE
            if date.fromisoformat(term.start) <= today
            else RECENT_TERM_REFRESH_AGE
        )
    elif previous.get("lesson_infos_unavailable") or previous.get(
        "unavailable_lesson_codes"
    ):
        max_age = RECENT_TERM_REFRESH_AGE
    stamp = _time(previous.get("refreshed_at"), now)
    fresh_signature = (
        previous.get("lesson_signature")
        if not explicit
        and stamp is not None
        and (max_age is None or now - stamp < max_age)
        else None
    )

    if (
        ended
        and not explicit
        and not recheck
        and fresh_signature == cached_signature
        and (previous.get("lesson_index_source") != "curriculum" or use_archive)
    ):
        if metadata != previous:
            with store.transaction():
                store.put_metadata({key: json.dumps(metadata, ensure_ascii=False)})
        return True

    profiles, absent, public = None, [], None
    lessons = cached
    if use_archive:
        try:
            profiles, absent = await _profiles(session, term.id, cached, complete=True)
        except LessonIndexMismatchError as error:
            LOGGER.info("Checking live index after a curriculum mismatch: %s", error)
        except httpx.HTTPStatusError as error:
            if error.response.status_code not in HISTORIC_NOT_FOUND:
                raise
    archive_confirmed = profiles is not None
    if archive_confirmed:
        source = "curriculum"
    else:
        public, lessons = await _public_index(session, term.id, cached, ended)
        source = (
            "public" if public is not None else ("cached" if lessons else "unavailable")
        )
        if public is None:
            LOGGER.warning(
                "Official lesson index unavailable for semester %s (%s)",
                term.id,
                source,
            )
    signature = _signature(lessons)
    metadata.update(lesson_index_source=source, lesson_index_checked_at=now.isoformat())
    reused = fresh_signature == signature
    if not reused:
        if lessons and not archive_confirmed:
            profiles, absent = await _profiles(
                session,
                term.id,
                lessons,
                allow_absence=ended and not previous.get("lesson_profile_rows"),
            )
        count = len(profiles.root) if profiles is not None else 0
        if count == 0 and previous.get("lesson_profile_rows", 0):
            raise ValueError(
                f"Existing lesson profiles became empty for semester {term.id}"
            )
        metadata.update(
            lesson_signature=signature,
            lesson_count=len(lessons),
            lesson_profile_rows=count,
            unavailable_lesson_codes=absent,
            lesson_infos_unavailable=profiles is None,
            refreshed_at=now.isoformat(),
        )

    public_url = (
        await resource_url("catalog.lessons", {"semester": str(term.id)})
        if not archive_confirmed
        else None
    )
    profile_url = (
        await resource_url("catalog.lessonProfiles", {"codes": [], "semester": term.id})
        if not reused
        else None
    )
    with store.transaction():
        if public_url is not None:
            _replace(store, CATALOG_PUBLIC_LESSONS, public, public_url, term.id)
        if profile_url is not None:
            _replace(store, CATALOG_LESSON_INFOS, profiles, profile_url, term.id)
            if profiles is not None:
                table = store.table(CATALOG_LESSON_INFOS)
                for name, (unique, fields) in PROFILE_INDEXES.items():
                    Index(
                        name, *(table.c[field] for field in fields), unique=unique
                    ).create(store.session.connection(), checkfirst=True)
        store.put_metadata({key: json.dumps(metadata, ensure_ascii=False)})
    return not explicit or (
        public is not None and not metadata["lesson_infos_unavailable"]
    )


async def refresh_catalog_semester_details(
    session: RequestSession,
    store: SQLiteModelStore,
    *,
    semester_ids: Collection[int] | None = None,
    semester_response: TeachSemesterListResponse | None = None,
) -> None:
    now = datetime.now(UTC)
    today = now.astimezone(TIME_ZONE).date()
    response = semester_response
    if response is None:
        response = TeachSemesterListResponse.model_validate(
            await _get(session, "catalog.semesters")
        )
    terms, seen = {}, set()
    for term in response.root or ():
        if term.id is None or term.id <= 0 or term.id in seen:
            raise ValueError("Public semester index contains invalid or duplicate IDs")
        seen.add(term.id)
        if term.start is not None and term.end is not None:
            if date.fromisoformat(term.end) < date.fromisoformat(term.start):
                raise ValueError(f"Invalid semester dates for {term.id}")
            terms[term.id] = term
    if not response.root:
        raise ValueError("Public semester index was empty")
    url = await resource_url("catalog.semesters")
    with store.transaction():
        _replace(store, CATALOG_PUBLIC_SEMESTERS, response, url)
    curriculum, verified = _stored_indexes(store, CATALOG_LESSONS)
    public, _ = _stored_indexes(store, CATALOG_PUBLIC_LESSONS)
    cached = {**curriculum, **public}
    if semester_ids is not None:
        if not semester_ids:
            raise ValueError("At least one explicit semester ID is required")
        if unknown := set(semester_ids) - terms.keys():
            raise ValueError(
                f"Unknown or undated public semester IDs: {sorted(unknown)}"
            )
        selected = [terms[id_] for id_ in set(semester_ids)]
    else:
        selected = [
            term
            for term in terms.values()
            if date.fromisoformat(term.start) <= today
            and (
                term.isLast
                or date.fromisoformat(term.end) >= today
                or term.id in cached
            )
        ]
        upcoming = sorted(
            (term for term in terms.values() if date.fromisoformat(term.start) > today),
            key=lambda term: (term.start, term.id),
        )
        # Wait until the public index exists before probing a future term.
        selected.extend(term for term in upcoming[:1] if term.id in cached)
    if not selected:
        raise ValueError("Public semester index provided no active or cached semesters")
    active = [
        term
        for term in selected
        if date.fromisoformat(term.start) <= today <= date.fromisoformat(term.end)
    ]
    future = sorted(
        (term for term in selected if date.fromisoformat(term.start) > today),
        key=lambda term: (term.start, term.id),
    )
    daily_ids = {term.id for term in active}
    daily_ids.update(term.id for term in future[: max(0, 2 - len(daily_ids))])
    failures = []
    for term in sorted(selected, key=lambda row: (row.start, row.id), reverse=True):
        signature = _signature(curriculum[term.id]) if term.id in verified else None
        try:
            if await _refresh_term(
                session,
                store,
                term,
                cached.get(term.id, {}),
                now,
                explicit=semester_ids is not None,
                public_cached=term.id in public,
                curriculum=signature,
                refresh_interval=(
                    timedelta(days=1 if term.id in daily_ids else 7)
                    if term.id in daily_ids or date.fromisoformat(term.start) > today
                    else None
                ),
            ):
                continue
        except (httpx.HTTPError, ValueError) as error:
            LOGGER.warning(
                "Public semester %s refresh failed; last committed snapshot kept: %s",
                term.id,
                type(error).__name__,
            )
        failures.append(term.id)
    if failures:
        raise RuntimeError(f"Public semester details refresh incomplete: {failures}")
