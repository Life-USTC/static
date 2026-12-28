"""Cache and publication rules for the Catalog roster and JW timetable."""

import logging
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import parse_qsl

import httpx
from sqlalchemy import delete, or_, select

from src.guesses import SQLiteGuessStore
from src.school_core import source_url
from src.sqlite_store import SQLiteModelStore
from src.upstream_contracts import (
    CATALOG_EXAMS,
    CATALOG_LESSONS,
    CATALOG_SEMESTERS,
    JW_SCHEDULES,
)

LOGGER = logging.getLogger(__name__)
JW_SCHEDULE_CHUNK_SIZE = 100
UPSTREAM_UNAVAILABLE = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
    httpx.HTTPStatusError,
)


@dataclass(frozen=True, slots=True)
class SemesterFetch:
    id: int
    ok: bool
    fetched_at: str
    chunk_index: int | None

    def has_valid_timestamp(self, now: datetime) -> bool:
        return valid_fetch_time(self.fetched_at, now)


def valid_fetch_time(timestamp: str | None, now: datetime) -> bool:
    if not timestamp:
        return False
    try:
        return datetime.fromisoformat(timestamp) <= now
    except (TypeError, ValueError):
        return False


def refresh_due(timestamp: str | None, now: datetime, interval: timedelta) -> bool:
    try:
        observed = datetime.fromisoformat(timestamp) if timestamp else None
    except (TypeError, ValueError):
        return True
    return observed is None or now - observed >= interval


def semester_fetches(
    store: SQLiteModelStore, source: str
) -> dict[str, list[SemesterFetch]]:
    table = store.table("upstream_fetches")
    grouped: dict[str, list[SemesterFetch]] = defaultdict(list)
    rows = store.session.execute(
        select(table.c.id, table.c.ok, table.c.context, table.c.fetched_at).where(
            table.c.source == source
        )
    )
    for fetch_id, ok, context, fetched_at in rows:
        values = dict(parse_qsl(context or ""))
        semester_id = values.get("semester_id", "")
        if not semester_id.isdecimal():
            if ok:
                raise ValueError(
                    f"Missing semester context for {source} fetch {fetch_id}"
                )
            continue
        chunk = values.get("chunk_index", "")
        grouped[semester_id].append(
            SemesterFetch(
                fetch_id,
                bool(ok),
                fetched_at,
                int(chunk) if chunk.isdecimal() else None,
            )
        )
    return grouped


def completed_fetch(receipts: Iterable[SemesterFetch]) -> bool:
    return [row.ok for row in receipts] == [True]


def semester_id_list(ids: Iterable[str]) -> str:
    return ",".join(sorted(ids, key=int))


def read_metadata(store: SQLiteModelStore, *prefixes: str) -> dict[str, str]:
    table = store.table("metadata")
    statement = select(table.c.key, table.c.value)
    if prefixes:
        statement = statement.where(
            or_(
                *(
                    table.c.key.startswith(prefix, autoescape=True)
                    for prefix in prefixes
                )
            )
        )
    return {key: value for key, value in store.session.execute(statement)}


def unavailable_error(error: httpx.HTTPError) -> str:
    """Use public diagnostics that exclude authenticated request URLs."""
    if isinstance(error, httpx.HTTPStatusError):
        if error.response.status_code not in {502, 504}:
            raise error
        return f"HTTP {error.response.status_code}"
    return type(error).__name__


def expected_jw_chunks_key(semester_id: str) -> str:
    return f"jw_schedule_expected_chunk_count_{semester_id}"


def complete_jw_chunks(receipts: Collection[SemesterFetch], expected: int) -> bool:
    chunks = [receipt.chunk_index for receipt in receipts if receipt.ok]
    return (
        all(receipt.ok for receipt in receipts)
        and len(chunks) == expected
        and set(chunks) == set(range(expected))
    )


def _lesson_ids(store: SQLiteModelStore, name: str) -> dict[str, list[int]]:
    if not store.has_table(name):
        return {}
    lessons = store.table(name)
    if "semester_id" not in lessons.c:
        return {}
    result: dict[str, list[int]] = defaultdict(list)
    for term, lesson_id in store.session.execute(
        select(lessons.c.semester_id, lessons.c.id)
    ):
        if term is not None:
            result[str(term)].append(lesson_id)
    return result


def _incomplete_semesters(
    store: SQLiteModelStore, targets: set[str]
) -> dict[str, tuple[str, str]]:
    catalog = semester_fetches(store, CATALOG_LESSONS)
    jw = semester_fetches(store, JW_SCHEDULES)
    catalog_ids = _lesson_ids(store, CATALOG_LESSONS)
    jw_ids = _lesson_ids(store, f"{JW_SCHEDULES}_result_lessonList")
    metadata = read_metadata(store, "jw_schedule_expected_chunk_count_")
    conflicts = {}
    for term in sorted(targets, key=int):
        if not completed_fetch(catalog.get(term, ())):
            conflicts[term] = (CATALOG_LESSONS, "Catalog lesson roster is unavailable")
            continue
        roster = catalog_ids.get(term, [])
        scheduled = jw_ids.get(term, [])
        expected = (len(roster) + JW_SCHEDULE_CHUNK_SIZE - 1) // JW_SCHEDULE_CHUNK_SIZE
        recorded = metadata.get(expected_jw_chunks_key(term))
        if (
            (recorded is None and expected == 0)
            or (recorded is not None and recorded != str(expected))
            or not complete_jw_chunks(jw.get(term, ()), expected)
        ):
            conflicts[term] = (
                JW_SCHEDULES,
                "JW schedule chunks are unavailable or incomplete",
            )
        elif len(roster) != len(scheduled) or set(roster) != set(scheduled):
            conflicts[term] = (JW_SCHEDULES, "JW and Catalog lesson IDs differ")
    return conflicts


def finalize_curriculum(
    store: SQLiteModelStore,
    guesses: SQLiteGuessStore,
    *,
    restore_previous: Callable[[set[str]], set[str]] | None = None,
    failed_sources: Collection[str] = (),
) -> None:
    semesters = store.table(CATALOG_SEMESTERS)
    targets = {str(term) for term in store.session.scalars(select(semesters.c.id))}
    if not targets:
        raise ValueError("Cannot publish curriculum without Catalog semesters")

    conflicts = _incomplete_semesters(store, targets)
    retained = set()
    if restore_previous is not None:
        attempts = read_metadata(
            store,
            "catalog_lesson_failed_semester_ids",
            "catalog_lesson_refreshed_semester_ids",
            "jw_schedule_failed_semester_ids",
            "jw_schedule_refreshed_semester_ids",
        )

        def terms(key: str) -> set[str]:
            return set(filter(None, attempts.get(key, "").split(",")))

        catalog_failed, catalog_refreshed = (
            (targets, set())
            if "catalog" in failed_sources
            else (
                terms("catalog_lesson_failed_semester_ids"),
                terms("catalog_lesson_refreshed_semester_ids"),
            )
        )
        jw_failed, jw_refreshed = (
            (targets, set())
            if "jw" in failed_sources
            else (
                terms("jw_schedule_failed_semester_ids"),
                terms("jw_schedule_refreshed_semester_ids"),
            )
        )
        inconsistent = (catalog_failed & jw_refreshed) | (jw_failed & catalog_refreshed)
        fallback = (conflicts.keys() | inconsistent) & targets
        if fallback:
            restored = restore_previous(fallback)
            conflicts = _incomplete_semesters(store, targets)
            retained = restored & (fallback - conflicts.keys())

    catalog = semester_fetches(store, CATALOG_LESSONS)
    jw = semester_fetches(store, JW_SCHEDULES)
    extra_jw_terms = jw.keys() - targets
    receipts = [
        receipt.id
        for term in conflicts
        for receipt in (*catalog.get(term, ()), *jw.get(term, ()))
    ]
    receipts.extend(receipt.id for term in extra_jw_terms for receipt in jw[term])
    store.delete_fetches(receipts)
    metadata = store.table("metadata")
    removed_count_keys = [
        expected_jw_chunks_key(term) for term in conflicts.keys() | extra_jw_terms
    ]
    if removed_count_keys:
        store.session.execute(
            delete(metadata).where(metadata.c.key.in_(removed_count_keys))
        )

    for term, (source, error) in conflicts.items():
        is_catalog = source == CATALOG_LESSONS
        store.record_fetch(
            source=source,
            method="GET" if is_catalog else "POST",
            url=source_url("catalog.lessons", {"semester": term})
            if is_catalog
            else source_url("jw.schedule"),
            context={"semester_id": term},
            ok=False,
            error=error,
        )
        LOGGER.warning("Curriculum unavailable for semester %s: %s", term, error)

    exams = semester_fetches(store, CATALOG_EXAMS)
    exams_missing = {
        term for term in targets if not completed_fetch(exams.get(term, ()))
    }
    if any(not exams.get(term) for term in exams_missing):
        raise RuntimeError("Catalog exams missing explicit success/failure provenance")
    store.put_metadata(
        {
            "jw_schedule_chunk_size": JW_SCHEDULE_CHUNK_SIZE,
            "curriculum_fetch_status": (
                "partial_sources_unavailable"
                if conflicts or exams_missing
                else "complete"
            ),
            "curriculum_successful_semester_ids": semester_id_list(
                targets - conflicts.keys()
            ),
            "curriculum_unavailable_semester_ids": semester_id_list(conflicts),
            "curriculum_retained_semester_ids": semester_id_list(retained),
            "catalog_exam_successful_semester_ids": semester_id_list(
                targets - exams_missing
            ),
            "catalog_exam_unavailable_semester_ids": semester_id_list(exams_missing),
        }
    )
    guesses.rebuild_from_snapshot(store)
