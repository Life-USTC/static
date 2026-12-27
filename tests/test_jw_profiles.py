import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from src.http import RequestSession
from src.models.api.jw_ws_schedule_table_datum import LessonListItem
from src.platforms.jw import (
    COURSES,
    LESSONS,
    _get_jw_user_id,
    fetch_jw_courses_json,
    refresh_jw,
)
from src.sqlite_store import SQLiteModelStore
from src.upstream_contracts import JW_SCHEDULES


def _roomless_roster(rows):
    return {
        "data": [{"roomType": None, **row} for row in rows],
        "_page_": {
            "currentPage": 1,
            "rowsInPage": len(rows),
            "rowsPerPage": len(rows),
            "totalRows": len(rows),
            "totalPages": int(bool(rows)),
        },
    }


def _schedule(lesson_ids):
    return {
        "result": {
            "lessonList": [
                dict.fromkeys(LessonListItem.model_fields) | {"id": lesson_id}
                for lesson_id in lesson_ids
            ],
            "scheduleList": [],
            "scheduleGroupList": [],
        }
    }


async def _mock_schedule(_session, lesson_ids):
    return _schedule(lesson_ids)


class JwProfileSmokeTest(unittest.IsolatedAsyncioTestCase):
    async def test_user_id_decision_uses_redirect_without_ticket_or_fragment(self):
        session = AsyncMock()
        destination = "https://jw.ustc.edu.cn/for-std/course-select/123"
        session.get.return_value.url = f"{destination}?ticket=fixture#section"
        with patch("src.platforms.jw.decide", AsyncMock(return_value="123")) as decide:
            self.assertEqual(await _get_jw_user_id(session), "123")
        decide.assert_awaited_once_with("jw.user_id", {"url": destination})

    async def test_jw_roster_supplies_both_profiles_and_schedule_chunks(self):
        paths = []
        requested_pages = []
        requested_schedule_ids = []
        course_select = "/for-std/course-select"
        index = "/for-std/lesson-search/index/123"
        search = "/for-std/lesson-search/semester/461/search/123"

        def upstream(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.host, "jw.ustc.edu.cn")
            path = request.url.path
            if path == "/ws/schedule-table/datum":
                self.assertEqual(request.method, "POST")
                form = json.loads(request.content)
                chunk = tuple(int(value) for value in form["lessonIds"])
                requested_schedule_ids.append(chunk)
                return httpx.Response(200, json=_schedule(chunk))
            self.assertEqual(request.method, "GET")
            paths.append(path)
            if path == course_select:
                return httpx.Response(302, headers={"Location": course_select + "/123"})
            if path == course_select + "/123":
                return httpx.Response(200)
            if path == index:
                return httpx.Response(
                    200,
                    text='<select id="semester"><option value="461">'
                    "2026年秋季学期</option></select>",
                )
            self.assertEqual(path, search)
            self.assertEqual(
                request.headers["referer"], "https://jw.ustc.edu.cn" + index
            )
            paging = request.url.params["queryPage__"]
            requested_pages.append(paging)
            self.assertIn(paging, {"1,200", "2,200"})
            page = int(paging.split(",")[0])
            first, last = (1, 200) if page == 1 else (201, 201)
            rows = [
                {
                    "id": lesson_id,
                    "code": f"JW.{lesson_id}",
                    "course": {"id": 11, "code": "JW", "nameZh": "测试课程"},
                    "semester": {"id": 461, "endDate": "2099-01-01"},
                    "roomType": None,
                }
                for lesson_id in range(first, last + 1)
            ]
            return httpx.Response(
                200,
                json={
                    "data": rows,
                    "_page_": {
                        "currentPage": page,
                        "rowsInPage": len(rows),
                        "rowsPerPage": 200,
                        "totalRows": 201,
                        "totalPages": 2,
                    },
                },
            )

        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / "snapshot.sqlite"
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(upstream), follow_redirects=True
            ) as client:
                with closing(SQLiteModelStore(snapshot)) as store:
                    await refresh_jw(RequestSession(client=client, page=None), store)
            with closing(sqlite3.connect(snapshot)) as published:
                self.assertEqual(
                    published.execute(
                        f"SELECT id, courseId, semester_id FROM {LESSONS} ORDER BY id"
                    ).fetchall(),
                    [(lesson_id, 11, "461") for lesson_id in range(1, 202)],
                )
                self.assertEqual(
                    published.execute(
                        "SELECT id, json_extract(payload_json, '$.name.cn') "
                        f"FROM {COURSES}"
                    ).fetchall(),
                    [(11, "测试课程")],
                )
                self.assertEqual(
                    published.execute(
                        f"SELECT id, chunk_index FROM {JW_SCHEDULES}_result_lessonList "
                        "ORDER BY id"
                    ).fetchall(),
                    [
                        (lesson_id, (lesson_id - 1) // 100)
                        for lesson_id in range(1, 202)
                    ],
                )
                self.assertEqual(
                    published.execute("PRAGMA foreign_key_check").fetchall(), []
                )
        self.assertEqual(
            paths, [course_select, course_select + "/123", index, search, search]
        )
        self.assertEqual(requested_pages, ["1,200", "2,200"])
        self.assertEqual(
            sorted(requested_schedule_ids),
            [tuple(range(1, 101)), tuple(range(101, 201)), (201,)],
        )

    async def test_historical_refresh_keeps_the_newer_course_profile(self):
        store = SQLiteModelStore(":memory:")
        self.addCleanup(store.close)
        older, newer = "400", "461"
        terms = [(newer, "2025年秋季学期"), (older, "2024年秋季学期")]

        async def fetch(_session, semester_id):
            return _roomless_roster(
                [
                    {
                        "id": int(semester_id),
                        "code": f"001.{semester_id}",
                        "course": {
                            "id": 1,
                            "code": "001",
                            "nameZh": f"课程 {semester_id}",
                        },
                        "semester": {"id": int(semester_id), "endDate": "2020-01-01"},
                    }
                ]
            )

        with (
            patch("src.platforms.jw.fetch_jw_semesters", AsyncMock(return_value=terms)),
            patch(
                "src.platforms.jw.fetch_jw_courses_json",
                AsyncMock(side_effect=fetch),
            ) as requests,
            patch("src.platforms.jw.fetch_jw_schedule_table_json", _mock_schedule),
        ):
            session = AsyncMock()
            await refresh_jw(session, store)
            with store.conn:
                store.conn.execute(
                    "DELETE FROM metadata WHERE key=?",
                    (f"jw_catalog_semester_{older}",),
                )
            requests.reset_mock()
            await refresh_jw(session, store)
            requests.assert_awaited_once_with(session, older)

        self.assertEqual(
            store.conn.execute(
                f"SELECT semester_id, json_extract(payload_json, '$.name.cn') "
                f"FROM {COURSES} WHERE id=1"
            ).fetchone(),
            (newer, f"课程 {newer}"),
        )
        self.assertEqual(
            store.conn.execute(
                f"SELECT semester_id FROM {LESSONS} ORDER BY id"
            ).fetchall(),
            [(older,), (newer,)],
        )
        self.assertEqual(store.conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    async def test_paginated_list_checks_completeness(self):
        def page(index, total=201):
            rows = [
                {"id": i} for i in range((index - 1) * 200, min(index * 200, total))
            ]
            return {
                "data": rows,
                "_page_": {
                    "currentPage": index,
                    "rowsInPage": len(rows),
                    "rowsPerPage": 200,
                    "totalRows": total,
                    "totalPages": 2,
                },
            }

        session = AsyncMock()
        session.get_json.side_effect = [page(1), page(2)]
        with patch("src.platforms.jw._get_jw_user_id", AsyncMock(return_value="1")):
            self.assertEqual(
                len((await fetch_jw_courses_json(session, "461"))["data"]), 201
            )
            session.get_json.side_effect = [page(1), page(2, 202)]
            with self.assertRaisesRegex(ValueError, "changed during pagination"):
                await fetch_jw_courses_json(session, "461")

    async def test_profile_refresh_retains_failed_semester_and_skips_fresh_data(self):
        store = SQLiteModelStore(":memory:")
        self.addCleanup(store.close)
        course = {
            "id": 1,
            "code": "001",
            "nameZh": "测试",
            "credits": 0,
            "seasons": ["AUTUMN"],
            "introduction": "简介",
            "enabled": True,
        }
        row = {
            "id": 2,
            "code": "001.01",
            "course": course,
            "semester": {"id": 461, "endDate": "2020-01-15"},
            "credits": 2,
            "teacherAssignmentList": [{"person": {"private": "discard"}}],
        }
        with (
            patch(
                "src.platforms.jw.fetch_jw_semesters",
                AsyncMock(return_value=[("461", "2026年秋季学期")]),
            ) as terms,
            patch(
                "src.platforms.jw.fetch_jw_courses_json",
                AsyncMock(return_value=_roomless_roster([row])),
            ) as fetch,
            patch("src.platforms.jw.fetch_jw_schedule_table_json", _mock_schedule),
        ):
            await refresh_jw(AsyncMock(), store)
            with store.conn:
                store.conn.execute(
                    "UPDATE metadata SET value=json_set(value, '$.fetched_at', ?) "
                    "WHERE key='jw_catalog_semester_461'",
                    ("2020-02-01T00:00:00+00:00",),
                )
                store.conn.execute(
                    "UPDATE upstream_fetches SET fetched_at='2020-02-01T00:00:00+00:00'"
                )
            await refresh_jw(AsyncMock(), store)
            fetch.assert_awaited_once()
            self.assertEqual(terms.await_count, 2)
            profile = json.loads(
                store.conn.execute(f"SELECT payload_json FROM {COURSES}").fetchone()[0]
            )
            self.assertEqual(profile["credit"], 0)
            self.assertEqual(profile["jw"]["seasons"], ["AUTUMN"])
            self.assertEqual(profile["desc"]["cn"], "简介")
            self.assertNotIn("private", json.dumps(profile))
            self.assertEqual(
                store.conn.execute(f"SELECT courseId FROM {LESSONS}").fetchone()[0], 1
            )
            store.conn.execute(
                "DELETE FROM metadata WHERE key='jw_catalog_semester_461'"
            )
            store.conn.commit()
            fetch.side_effect = httpx.ConnectError("request failed")
            await refresh_jw(AsyncMock(), store)
            self.assertEqual(
                store.conn.execute(
                    "SELECT value FROM metadata WHERE key='jw_catalog_failed_semesters'"
                ).fetchone(),
                ("461",),
            )
            self.assertEqual(
                store.conn.execute(f"SELECT COUNT(*) FROM {LESSONS}").fetchone()[0], 1
            )
            self.assertEqual(
                store.conn.execute("PRAGMA foreign_key_check").fetchall(), []
            )
