import asyncio
import json
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from json import JSONDecodeError
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from sqlalchemy import select

from src.curriculum import (
    expected_jw_chunks_key,
    finalize_curriculum,
    read_metadata,
    semester_fetches,
)
from src.guesses import SQLiteGuessStore
from src.http import RequestSession
from src.models.api.catalog_api_teach_lesson_list_for_teach import (
    Course,
    TeacherAssignmentListItem,
    TeachLessonListItem,
    TeachLessonListResponse,
)
from src.models.semester import Semester
from src.observed_contracts import ObservedContractCollector
from src.platforms.catalog.semesters import (
    _cached_semester_ids,
    _collect_semesters,
    _course_ids_by_code_from_response,
    _semester_has_ended,
    _semesters_to_refresh,
    _store_catalog_exams,
    _store_catalog_semesters,
    _stored_course_ids_by_code,
    refresh_catalog_curriculum,
)
from src.platforms.jw import refresh_jw
from src.sqlite_store import SQLiteModelStore
from src.upstream_contracts import CATALOG_EXAMS, CATALOG_LESSONS, JW_SCHEDULES


def _semester(
    semester_id: str,
    *,
    end_date: int = 0,
) -> Semester:
    return Semester(
        id=semester_id,
        name=f"semester {semester_id}",
        startDate=0,
        endDate=end_date,
    )


def _catalog_lesson(
    lesson_id: int,
    *,
    course_id: int | None,
    course_code: str | None,
    course_cn: str | None = "课程",
) -> TeachLessonListItem:
    values = {name: None for name in TeachLessonListItem.model_fields}
    values["id"] = lesson_id
    if course_id is not None or course_code is not None:
        course_values = {name: None for name in Course.model_fields}
        course_values.update(id=course_id, code=course_code, cn=course_cn)
        values["course"] = Course(**course_values)
    return TeachLessonListItem(**values)


class CatalogCourseIdentityTest(unittest.TestCase):
    def test_preserves_distinct_lesson_and_course_ids(self) -> None:
        response = TeachLessonListResponse(
            root=[_catalog_lesson(181384, course_id=144481, course_code="MATH1001")]
        )
        store = SQLiteModelStore(":memory:")
        try:
            store.register_response_model(
                table_name="catalog_teach_lesson_list_for_teach",
                response_model=TeachLessonListResponse,
            )
            fetch_id = store.record_fetch(source="catalog", method="GET", url="test")
            store.store_response(
                table_name="catalog_teach_lesson_list_for_teach",
                response=response,
                fetch_id=fetch_id,
            )

            mapping = _stored_course_ids_by_code(store)
            stored_ids = store.conn.execute(
                """
                SELECT lesson.id, course.id
                FROM catalog_teach_lesson_list_for_teach AS lesson
                JOIN catalog_teach_lesson_list_for_teach_course AS course
                  ON course.parent_store_id = lesson.store_id
                """
            ).fetchone()
        finally:
            store.close()

        self.assertEqual(mapping, {"MATH1001": 144481})
        self.assertEqual(stored_ids, (181384, 144481))

    def test_rejects_conflicting_course_id_and_code_mappings(self) -> None:
        conflicting_code = TeachLessonListResponse(
            root=[
                _catalog_lesson(1, course_id=10, course_code="A"),
                _catalog_lesson(2, course_id=11, course_code="A"),
            ]
        )
        conflicting_id = TeachLessonListResponse(
            root=[
                _catalog_lesson(1, course_id=10, course_code="A"),
                _catalog_lesson(2, course_id=10, course_code="B"),
            ]
        )

        with self.assertRaisesRegex(ValueError, "maps to both"):
            _course_ids_by_code_from_response(conflicting_code)
        with self.assertRaisesRegex(ValueError, "maps to both"):
            _course_ids_by_code_from_response(conflicting_id)

    def test_rejects_changed_course_id_from_previous_snapshot(self) -> None:
        response = TeachLessonListResponse(
            root=[_catalog_lesson(1, course_id=11, course_code="A")]
        )

        with self.assertRaisesRegex(ValueError, "changed id from 10 to 11"):
            _course_ids_by_code_from_response(
                response, previous_course_ids_by_code={"A": 10}
            )

    def test_rejects_duplicate_lesson_and_missing_course(self) -> None:
        duplicate_lesson = TeachLessonListResponse(
            root=[
                _catalog_lesson(1, course_id=10, course_code="A"),
                _catalog_lesson(1, course_id=10, course_code="A"),
            ]
        )
        missing_course = TeachLessonListResponse(
            root=[_catalog_lesson(1, course_id=None, course_code=None)]
        )

        with self.assertRaisesRegex(ValueError, "Duplicate catalog lesson"):
            _course_ids_by_code_from_response(duplicate_lesson)
        with self.assertRaisesRegex(ValueError, "has no valid course"):
            _course_ids_by_code_from_response(missing_course)

    def test_rejects_course_without_chinese_name(self) -> None:
        response = TeachLessonListResponse(
            root=[
                _catalog_lesson(
                    1,
                    course_id=10,
                    course_code="A",
                    course_cn=None,
                )
            ]
        )

        with self.assertRaisesRegex(ValueError, "has no valid course name"):
            _course_ids_by_code_from_response(response)

    def test_rejects_multiple_stored_courses_for_one_lesson(self) -> None:
        response = TeachLessonListResponse(
            root=[_catalog_lesson(1, course_id=10, course_code="A")]
        )
        store = SQLiteModelStore(":memory:")
        try:
            store.register_response_model(
                table_name="catalog_teach_lesson_list_for_teach",
                response_model=TeachLessonListResponse,
            )
            fetch_id = store.record_fetch(source="catalog", method="GET", url="test")
            store.store_response(
                table_name="catalog_teach_lesson_list_for_teach",
                response=response,
                fetch_id=fetch_id,
            )
            parent_store_id = store.conn.execute(
                "SELECT store_id FROM catalog_teach_lesson_list_for_teach"
            ).fetchone()[0]
            store.conn.execute(
                """
                INSERT INTO catalog_teach_lesson_list_for_teach_course(
                    fetch_id, parent_store_id, id, code, cn, en
                ) VALUES(?, ?, ?, ?, ?, ?)
                """,
                (fetch_id, parent_store_id, 10, "A", None, None),
            )

            with self.assertRaisesRegex(ValueError, "has 2 courses"):
                _stored_course_ids_by_code(store)
        finally:
            store.close()


TERM = "201"
LESSON_ID = 181384


def _semester_payload(term: str, *, end: str = "2021-07-01") -> dict:
    return {
        "id": int(term),
        "nameZh": "2020年秋季学期",
        "code": None,
        "start": "2020-06-01",
        "end": end,
        "isLast": False,
    }


def _lesson_response(lesson_id: int = LESSON_ID) -> TeachLessonListResponse:
    lesson = _catalog_lesson(lesson_id, course_id=144481, course_code="MATH1001")
    lesson.teacherAssignmentList = [
        TeacherAssignmentListItem(cn="样例", en=None, departmentCode=None)
    ]
    return TeachLessonListResponse(root=[lesson])


def _jw_schedule(ids: list[int]) -> dict:
    # Anonymized scalar fields replayed from a published JW schedule response.
    fixture = Path(__file__).parent / "fixtures" / "jw" / "schedule_section.json"
    result = json.loads(fixture.read_text(encoding="utf-8"))["result"]
    lesson = result["lessonList"][0]
    schedule = result["scheduleList"][0]
    return {
        "result": {
            "lessonList": [lesson | {"id": lesson_id} for lesson_id in ids],
            "scheduleList": [schedule | {"lessonId": lesson_id} for lesson_id in ids],
            "scheduleGroupList": result["scheduleGroupList"],
        }
    }


class _Upstream:
    def __init__(self, *, catalog_id=LESSON_ID, jw_id=LESSON_ID):
        self.catalog_id = catalog_id
        self.jw_id = jw_id
        self.schedule_posts = []
        self.exam_error = None
        self.exam_timeouts = []
        self.exam_gateway_timeout = False
        self.schedule_error = None
        self.catalog_gets = []

    def catalog(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "catalog.ustc.edu.cn"
        assert request.method == "GET"
        path = request.url.path
        self.catalog_gets.append(path)
        match path:
            case "/api/teach/semester/list":
                result = [_semester_payload(TERM)]
            case "/api/teach/department/college-tree":
                result = []
            case "/api/teach/lesson/list-for-teach/201":
                result = (
                    []
                    if self.catalog_id is None
                    else _lesson_response(self.catalog_id).model_dump()
                )
            case "/api/teach/exam/list/201":
                self.exam_timeouts.append(request.extensions["timeout"]["read"])
                if self.exam_gateway_timeout:
                    self.exam_gateway_timeout = False
                    return httpx.Response(504)
                if self.exam_error:
                    raise self.exam_error
                result = []
            case _:
                raise AssertionError(path)
        return httpx.Response(200, json=result)

    def jw(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "jw.ustc.edu.cn"
        match request.url.path:
            case "/for-std/course-select":
                return httpx.Response(
                    302, headers={"Location": "/for-std/course-select/1"}
                )
            case "/for-std/course-select/1":
                return httpx.Response(200)
            case "/for-std/lesson-search/index/1":
                return httpx.Response(
                    200,
                    text='<select id="semester"><option value="201">'
                    "2020年秋季学期</option></select>",
                )
            case "/for-std/lesson-search/semester/201/search/1":
                rows = (
                    []
                    if self.jw_id is None
                    else [
                        {
                            "id": self.jw_id,
                            "code": "MATH1001.1",
                            "course": {"id": 144481, "code": "MATH1001"},
                            "semester": {"id": 201, "endDate": "2021-07-01"},
                            "roomType": None,
                        }
                    ]
                )
                return httpx.Response(
                    200,
                    json={
                        "data": rows,
                        "_page_": {
                            "currentPage": 1,
                            "totalPages": len(rows),
                            "rowsPerPage": 200,
                            "rowsInPage": len(rows),
                            "totalRows": len(rows),
                        },
                    },
                )
            case "/ws/schedule-table/datum":
                assert request.method == "POST"
                ids = [int(id_) for id_ in json.loads(request.content)["lessonIds"]]
                self.schedule_posts.append(ids)
                if self.schedule_error:
                    raise self.schedule_error
                return httpx.Response(200, json=_jw_schedule(ids))
            case _:
                raise AssertionError(request.url.path)


class CurriculumPublicationTest(unittest.IsolatedAsyncioTestCase):
    async def _collect(self, upstream, store, *, verify=False):
        async with (
            httpx.AsyncClient(
                transport=httpx.MockTransport(upstream.catalog)
            ) as catalog,
            httpx.AsyncClient(
                transport=httpx.MockTransport(upstream.jw), follow_redirects=True
            ) as jw,
        ):
            with store.transaction():
                await refresh_catalog_curriculum(
                    RequestSession(client=catalog, page=None),
                    store,
                    verify_upstream_contract=verify,
                )
                await refresh_jw(
                    RequestSession(client=jw, page=None),
                    store,
                    verify_upstream_contract=verify,
                )

    async def test_source_data_parity_and_guesses_are_published_together(self):
        upstream = _Upstream()
        with (
            TemporaryDirectory() as directory,
            closing(SQLiteModelStore(":memory:")) as store,
            closing(SQLiteGuessStore(Path(directory) / "guesses.sqlite")) as guesses,
        ):
            await self._collect(upstream, store)
            finalize_curriculum(store, guesses)
            metadata = read_metadata(store)
            self.assertEqual(metadata["curriculum_fetch_status"], "complete")
            self.assertEqual(metadata["curriculum_successful_semester_ids"], TERM)
            self.assertEqual(metadata[expected_jw_chunks_key(TERM)], "1")
            self.assertEqual(upstream.schedule_posts, [[LESSON_ID]])
            rows = guesses.session.connection().exec_driver_sql(
                "SELECT lesson_id, teacherId FROM teacher_section_guesses"
            )
            self.assertEqual(rows.all(), [(LESSON_ID, 27)])

    async def test_empty_rosters_publish_without_schedule_posts(self):
        upstream = _Upstream(catalog_id=None, jw_id=None)
        with (
            TemporaryDirectory() as directory,
            closing(SQLiteModelStore(":memory:")) as store,
            closing(SQLiteGuessStore(Path(directory) / "guesses.sqlite")) as guesses,
        ):
            await self._collect(upstream, store)
            finalize_curriculum(store, guesses)
            metadata = read_metadata(store)
            self.assertEqual(metadata["curriculum_fetch_status"], "complete")
            self.assertEqual(metadata[expected_jw_chunks_key(TERM)], "0")
            self.assertEqual(upstream.schedule_posts, [])

    async def test_divergence_discards_partial_curriculum_even_with_same_chunk_count(
        self,
    ):
        upstream = _Upstream(jw_id=LESSON_ID + 1)
        with (
            TemporaryDirectory() as directory,
            closing(SQLiteModelStore(":memory:")) as store,
            closing(SQLiteGuessStore(Path(directory) / "guesses.sqlite")) as guesses,
        ):
            await self._collect(upstream, store)
            finalize_curriculum(store, guesses)
            metadata = read_metadata(store)
            self.assertEqual(upstream.schedule_posts, [[LESSON_ID + 1]])
            self.assertEqual(metadata["curriculum_unavailable_semester_ids"], TERM)
            self.assertNotIn(expected_jw_chunks_key(TERM), metadata)
            self.assertEqual(semester_fetches(store, CATALOG_LESSONS), {})
            self.assertFalse(semester_fetches(store, JW_SCHEDULES)[TERM][0].ok)
            for name in (CATALOG_LESSONS, f"{JW_SCHEDULES}_result_lessonList"):
                lessons = store.table(name)
                self.assertEqual(store.session.scalars(select(lessons.c.id)).all(), [])

    async def test_restores_one_known_pair_after_transient_schedule_failure(self):
        upstream = _Upstream()
        with (
            TemporaryDirectory() as directory,
            closing(SQLiteModelStore(":memory:")) as store,
            closing(SQLiteGuessStore(Path(directory) / "guesses.sqlite")) as guesses,
        ):
            await self._collect(upstream, store)
            original_schedule = semester_fetches(store, JW_SCHEDULES)[TERM]
            upstream.catalog_id += 1
            upstream.schedule_error = httpx.ConnectError("offline")
            await self._collect(upstream, store, verify=True)
            self.assertEqual(
                semester_fetches(store, JW_SCHEDULES)[TERM], original_schedule
            )

            def restore_previous(terms: set[str]) -> set[str]:
                self.assertEqual(terms, {TERM})
                context = {"semester_id": TERM}
                store.delete_source_fetches(
                    CATALOG_LESSONS, context=f"semester_id={TERM}"
                )
                store.store_fetched_response(
                    CATALOG_LESSONS,
                    f"https://catalog.ustc.edu.cn/api/teach/lesson/list-for-teach/{TERM}",
                    _lesson_response(),
                    context=context,
                    row_context=context,
                )
                return terms

            finalize_curriculum(store, guesses, restore_previous=restore_previous)
            metadata = read_metadata(store)
            self.assertEqual(metadata["curriculum_fetch_status"], "complete")
            self.assertEqual(metadata["curriculum_retained_semester_ids"], TERM)

    async def test_source_failure_restores_prior_pair_even_if_ids_match(self):
        upstream = _Upstream()
        with (
            TemporaryDirectory() as directory,
            closing(SQLiteModelStore(":memory:")) as store,
            closing(SQLiteGuessStore(Path(directory) / "guesses.sqlite")) as guesses,
        ):
            await self._collect(upstream, store)
            for source in ("catalog", "jw"):
                with self.subTest(source=source):
                    restore_previous = MagicMock(return_value={TERM})
                    finalize_curriculum(
                        store,
                        guesses,
                        restore_previous=restore_previous,
                        failed_sources={source},
                    )
                    restore_previous.assert_called_once_with({TERM})
                    self.assertEqual(
                        read_metadata(store)["curriculum_retained_semester_ids"], TERM
                    )
            finalize_curriculum(
                store,
                guesses,
                restore_previous=lambda _: set(),
                failed_sources={"jw"},
            )
            self.assertEqual(
                read_metadata(store)["curriculum_retained_semester_ids"], ""
            )

    async def test_failed_source_ignores_refresh_attempts_from_its_cache(self):
        with (
            TemporaryDirectory() as directory,
            closing(SQLiteModelStore(":memory:")) as store,
            closing(SQLiteGuessStore(Path(directory) / "guesses.sqlite")) as guesses,
        ):
            await self._collect(_Upstream(), store)
            # The failed JW job left the old list of refreshed terms in the cache.
            store.put_metadata(
                {
                    "catalog_lesson_failed_semester_ids": TERM,
                    "catalog_lesson_refreshed_semester_ids": "",
                }
            )
            restore_previous = MagicMock(return_value=set())
            finalize_curriculum(
                store,
                guesses,
                restore_previous=restore_previous,
                failed_sources={"jw"},
            )
            restore_previous.assert_not_called()

    async def test_retries_failed_exams_without_reloading_complete_history(self):
        upstream = _Upstream()
        upstream.exam_error = httpx.ReadTimeout("timed out")
        with (
            TemporaryDirectory() as directory,
            closing(SQLiteModelStore(":memory:")) as store,
            closing(SQLiteGuessStore(Path(directory) / "guesses.sqlite")) as guesses,
        ):
            await self._collect(upstream, store)
            finalize_curriculum(store, guesses)
            self.assertEqual(
                read_metadata(store)["catalog_exam_unavailable_semester_ids"], TERM
            )
            upstream.exam_error = None
            upstream.exam_gateway_timeout = True
            upstream.catalog_gets.clear()
            upstream.schedule_posts.clear()
            await self._collect(upstream, store)
            finalize_curriculum(store, guesses)
            self.assertNotIn(
                "/api/teach/lesson/list-for-teach/201", upstream.catalog_gets
            )
            self.assertIn("/api/teach/exam/list/201", upstream.catalog_gets)
            self.assertEqual(upstream.exam_timeouts, [120, 120, 120])
            self.assertEqual(upstream.schedule_posts, [])
            self.assertEqual(
                read_metadata(store)["curriculum_fetch_status"], "complete"
            )

    async def test_invalid_schedule_json_aborts_transaction(self):
        upstream = _Upstream()
        upstream.schedule_error = JSONDecodeError("not JSON", "<html>", 0)
        with closing(SQLiteModelStore(":memory:")) as store:
            with self.assertRaises(JSONDecodeError):
                await self._collect(upstream, store)
            self.assertEqual(semester_fetches(store, JW_SCHEDULES), {})


class CatalogCollectionTest(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_empty_or_invalid_semester_inventory(self):
        samples = (
            [],
            [_semester_payload(TERM), _semester_payload(TERM)],
            [_semester_payload("0")],
        )
        for payload in samples:
            with (
                self.subTest(payload=payload),
                closing(SQLiteModelStore(":memory:")) as store,
                patch(
                    "src.platforms.catalog.semesters.fetch_semesters_json",
                    AsyncMock(return_value=payload),
                ),
                self.assertRaises(ValueError),
            ):
                await _store_catalog_semesters(
                    MagicMock(), store, ObservedContractCollector()
                )

    async def test_unavailable_exams_are_recorded_as_failed(self):
        request = httpx.Request(
            "GET", "https://catalog.ustc.edu.cn/api/teach/exam/list/201"
        )
        for error in (
            httpx.ReadTimeout("timed out"),
            httpx.ConnectError("connection failed"),
            httpx.RemoteProtocolError("peer closed"),
            httpx.HTTPStatusError(
                "Bad Gateway",
                request=request,
                response=httpx.Response(502, request=request),
            ),
        ):
            with (
                self.subTest(error=error),
                closing(SQLiteModelStore(":memory:")) as store,
                patch(
                    "src.platforms.catalog.semesters.fetch_exams_json",
                    AsyncMock(side_effect=error),
                ),
            ):
                await _store_catalog_exams(
                    session=MagicMock(),
                    store=store,
                    contracts=ObservedContractCollector(),
                    semester_id=TERM,
                )
                self.assertFalse(semester_fetches(store, CATALOG_EXAMS)[TERM][0].ok)
                self.assertEqual(
                    _cached_semester_ids(store, CATALOG_EXAMS, datetime.now(UTC)), set()
                )

    async def test_invalid_exam_response_still_aborts(self):
        with (
            closing(SQLiteModelStore(":memory:")) as store,
            patch(
                "src.platforms.catalog.semesters.fetch_exams_json",
                AsyncMock(return_value=None),
            ),
            self.assertRaises(ValueError),
        ):
            await _store_catalog_exams(
                session=MagicMock(),
                store=store,
                contracts=ObservedContractCollector(),
                semester_id=TERM,
            )

    @patch("src.batch.asyncio.sleep", new_callable=AsyncMock)
    async def test_fast_semester_responses_still_space_request_starts(self, sleep):
        terms = [_semester("201"), _semester("202"), _semester("203")]
        await _collect_semesters(terms, AsyncMock(), description="test")
        self.assertEqual(sleep.await_count, 3)
        self.assertGreater(sleep.await_args_list[1].args[0], 3)

    @patch("src.platforms.catalog.semesters.SEMESTER_REQUEST_INTERVAL_SECONDS", 0)
    async def test_fatal_collection_cancels_requests_before_rollback(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def collect(semester):
            if semester.id == "201":
                try:
                    started.set()
                    await asyncio.Future()
                finally:
                    cancelled.set()
            await started.wait()
            raise ValueError("broken response")

        with self.assertRaisesRegex(ValueError, "broken response"):
            await _collect_semesters(
                [_semester("201"), _semester("202")], collect, description="test"
            )
        self.assertTrue(cancelled.is_set())


class SemesterCacheTest(unittest.TestCase):
    def test_refreshes_unended_and_missing_semesters(self):
        historical = _semester("201", end_date=100)
        missing = _semester("401", end_date=100)
        current = _semester("461", end_date=200)
        semesters = [historical, missing, current]
        self.assertTrue(_semester_has_ended(historical, 101))
        self.assertFalse(_semester_has_ended(historical, 100))
        self.assertFalse(_semester_has_ended(_semester("100"), 101))
        for verify, expected in ((False, [missing, current]), (True, semesters)):
            self.assertEqual(
                _semesters_to_refresh(
                    semesters,
                    cached_semester_ids={historical.id, current.id},
                    now_timestamp=101,
                    verify_upstream_contract=verify,
                ),
                expected,
            )

    def test_current_and_next_refresh_daily_far_future_refreshes_weekly(self):
        now = datetime(2026, 12, 28, tzinfo=UTC)
        current = Semester(
            "461", "current", int(now.timestamp() - 86400), int(now.timestamp() + 86400)
        )
        next_term = Semester(
            "481",
            "next",
            int(now.timestamp() + 30 * 86400),
            int(now.timestamp() + 90 * 86400),
        )
        far_future = Semester(
            "482",
            "far",
            int(now.timestamp() + 120 * 86400),
            int(now.timestamp() + 180 * 86400),
        )
        fetched = {
            term.id: now.isoformat() for term in (current, next_term, far_future)
        }
        cached = {current.id, next_term.id, far_future.id}
        self.assertEqual(
            _semesters_to_refresh(
                [current, next_term, far_future],
                cached_semester_ids=cached,
                fetched_at=fetched,
                now=now + timedelta(days=1),
                now_timestamp=(now + timedelta(days=1)).timestamp(),
                verify_upstream_contract=False,
            ),
            [current, next_term],
        )
        self.assertEqual(
            _semesters_to_refresh(
                [current, next_term, far_future],
                cached_semester_ids=cached,
                fetched_at=fetched,
                now=now + timedelta(days=8),
                now_timestamp=(now + timedelta(days=8)).timestamp(),
                verify_upstream_contract=False,
            ),
            [next_term, far_future],
        )

    def test_successful_historical_catalog_receipts_do_not_expire(self):
        now = datetime.now(UTC)
        with closing(SQLiteModelStore(":memory:")) as store:
            for source in (CATALOG_LESSONS, CATALOG_EXAMS):
                store.record_fetch(
                    source=source,
                    method="GET",
                    url="test",
                    context={"semester_id": TERM},
                )
            self.assertEqual(
                _cached_semester_ids(
                    store, CATALOG_LESSONS, now + timedelta(seconds=1)
                ),
                {TERM},
            )
            self.assertEqual(
                _cached_semester_ids(
                    store,
                    CATALOG_EXAMS,
                    now + timedelta(days=3650),
                ),
                {TERM},
            )


if __name__ == "__main__":
    unittest.main()
