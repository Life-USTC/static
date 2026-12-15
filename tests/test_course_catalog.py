import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import httpx

from src.http import RequestSession
from src.models.api.catalog_api_teach_course_infos import TeachCourseInfo
from src.platforms.catalog.courses import refresh_course_catalog
from src.sqlite_store import SQLiteModelStore
from src.upstream_contracts import CATALOG_COURSE_INFOS as TABLE

COURSE_SEARCH_URL = "https://catalog.ustc.edu.cn/api/teach/course/search?keyword="
COURSE_INFOS_URL = "https://catalog.ustc.edu.cn/api/teach/course/infos"


def summary(code, name="样例", valid=True):
    return dict(
        number=code, name=name, ename=None, valid=valid, lastTerm=None, dept=None
    )


def profile(code):
    fields = TeachCourseInfo.model_fields
    return dict.fromkeys(field.alias or name for name, field in fields.items()) | dict(
        id=17, code=code, valid=True, name={"cn": "样例", "en": None}
    )


class PublicCourseFixtureTest(unittest.IsolatedAsyncioTestCase):
    async def test_initial_index_retries_two_transient_failures(self):
        attempts = []

        def upstream(request: httpx.Request) -> httpx.Response:
            attempts.append((request.method, str(request.url)))
            if request.method == "GET":
                if len(attempts) <= 2:
                    raise httpx.ConnectError("fixture unreachable", request=request)
                return httpx.Response(200, json=[summary("COURSE-01")])
            return httpx.Response(200, json=[profile("COURSE-01")])

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            with closing(SQLiteModelStore(":memory:")) as store:
                with patch("src.http.retry_delay", return_value=0):
                    await refresh_course_catalog(
                        RequestSession(client=client, page=None), store
                    )
                self.assertEqual(
                    store.conn.execute(f"SELECT code FROM {TABLE}").fetchall(),
                    [("COURSE-01",)],
                )
        self.assertEqual(
            attempts,
            [("GET", COURSE_SEARCH_URL)] * 3 + [("POST", COURSE_INFOS_URL)],
        )

    async def test_initial_index_failure_preserves_the_validated_catalogue(self):
        failure = None
        attempts = []

        def upstream(request: httpx.Request) -> httpx.Response:
            attempts.append((request.method, str(request.url)))
            if request.method == "POST":
                return httpx.Response(200, json=[profile("COURSE-01")])
            if failure is httpx.ConnectError:
                raise httpx.ConnectError("fixture unreachable", request=request)
            if failure is httpx.HTTPStatusError:
                return httpx.Response(400)
            return httpx.Response(200, json=[summary("COURSE-01")])

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            with closing(SQLiteModelStore(":memory:")) as store:
                session = RequestSession(client=client, page=None)
                await refresh_course_catalog(session, store)
                previous = list(store.conn.iterdump())
                for failure, attempt_count in [
                    (httpx.ConnectError, 3),
                    (httpx.HTTPStatusError, 1),
                ]:
                    with self.subTest(error=failure.__name__):
                        attempts.clear()
                        with (
                            patch("src.http.retry_delay", return_value=0),
                            self.assertLogs(
                                "src.platforms.catalog.courses", level="WARNING"
                            ) as logs,
                            self.assertRaises(failure),
                        ):
                            await refresh_course_catalog(session, store)
                        self.assertEqual(
                            attempts, [("GET", COURSE_SEARCH_URL)] * attempt_count
                        )
                        self.assertEqual(
                            logs.output,
                            [
                                "WARNING:src.platforms.catalog.courses:"
                                "Initial public course index request failed "
                                f"({failure.__name__})"
                            ],
                        )
                        self.assertEqual(list(store.conn.iterdump()), previous)

    async def test_captured_catalog_responses_are_persisted_to_sqlite(self):
        # One unchanged search row and its detail from the 2026-11-20 snapshot.
        path = Path(__file__).parent / "fixtures/catalog/public_course_mpad6452p.json"
        fixture = json.loads(path.read_text(encoding="utf-8"))
        requests = []

        def upstream(request: httpx.Request) -> httpx.Response:
            route = (request.method, str(request.url))
            requests.append(route)
            if route == ("GET", COURSE_SEARCH_URL):
                return httpx.Response(200, json=fixture["search"])
            self.assertEqual(route, ("POST", COURSE_INFOS_URL))
            self.assertEqual(json.loads(request.content), {"codes": ["MPAD6452P"]})
            return httpx.Response(200, json=fixture["infos"])

        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / "catalog.sqlite"
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(upstream)
            ) as client:
                with closing(SQLiteModelStore(snapshot)) as store:
                    await refresh_course_catalog(
                        RequestSession(client=client, page=None), store
                    )
            with closing(sqlite3.connect(snapshot)) as db:
                rows = db.execute(
                    f"""
                    SELECT course.id, course.code, course.credit, names.cn, names.en,
                           fetch.method, fetch.url, fetch.context
                    FROM {TABLE} AS course
                    JOIN {TABLE}_name AS names ON names.parent_store_id=course.store_id
                    JOIN upstream_fetches AS fetch ON fetch.id=course.fetch_id
                    """
                ).fetchall()
                self.assertEqual(
                    rows,
                    [
                        (
                            144645,
                            "MPAD6452P",
                            1.5,
                            "专题讲座与研讨",
                            "Lectures and Seminars",
                            "POST",
                            COURSE_INFOS_URL,
                            "requested=1&returned=1",
                        )
                    ],
                )
        self.assertEqual(
            requests, [("GET", COURSE_SEARCH_URL), ("POST", COURSE_INFOS_URL)]
        )


class CourseCatalogTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = SQLiteModelStore(":memory:")
        self.addCleanup(self.store.close)
        self.db = self.store.conn
        self.enterContext(
            patch.multiple(
                "src.platforms.catalog.courses",
                DETAIL_BATCH_SIZE=2,
                DETAIL_REQUEST_INTERVAL_SECONDS=0,
            )
        )
        self.index = [summary(code) for code in ("001512", "B", "C")]
        self.profiles = {row["number"]: profile(row["number"]) for row in self.index}
        self.rest, self.probes, self.requests = {}, [], []
        self.index_reads = []
        self.omit = set()
        self.override = None

    async def get(self, url, **_):
        if url == COURSE_SEARCH_URL:
            return self.index_reads.pop(0) if self.index_reads else self.index
        (code,) = parse_qs(urlsplit(url).query)["keyword"]
        self.probes.append(code)
        return self.rest.get(code, [])

    async def post(self, url, data, **_):
        codes = data["codes"]
        self.requests.append(codes)
        if self.override is not None:
            return self.override
        return [
            self.profiles[code]
            for code in reversed(codes)
            if code in self.profiles and (len(codes) == 1 or code not in self.omit)
        ]

    async def refresh(self):
        self.requests.clear()
        await refresh_course_catalog(
            Mock(spec=RequestSession, get_json=self.get, post_json=self.post),
            self.store,
        )

    def saved(self):
        return dict(self.db.execute(f"SELECT code, payload_json FROM {TABLE}"))

    async def test_lossless_profiles_incremental_refresh_and_descendant_cleanup(self):
        syllabus = {
            "template": 1,
            "documents": '{"body":"<p>实验</p>"}',
            "periods": [
                {"experiment": "实验", "period": 1.5, "nameZh": "设计型"},
                {"experiment": "验证", "period": 2, "nameZh": "验证型"},
            ],
        }
        textbook = dict(
            nameZh="教材原名",
            nameEn=None,
            publish=1,
            author="样例作者",
            isbn="00001234",
            publishingHouse="样例出版社",
            edition="第一版",
            dates=None,
            price=30.25,
            type=None,
            grade=None,
            content="<p>说明</p>",
            remark=None,
        )
        self.profiles["B"].update(
            credit=2.5,
            desc={"cn": "<p>简介 &amp; 说明</p>", "en": None},
            syllabus=syllabus,
            textbooks=[textbook],
        )
        self.profiles["C"]["textbooks"] = []
        self.index.append(self.index[0])
        await self.refresh()
        self.assertEqual(
            {code: json.loads(raw) for code, raw in self.saved().items()}, self.profiles
        )
        book = self.db.execute(f"""
            SELECT course.code, textbook.isbn, textbook.content, description.cn
            FROM {TABLE} AS course
            JOIN {TABLE}_textbooks AS textbook
                ON textbook.parent_store_id = course.store_id
            JOIN {TABLE}_desc AS description
                ON description.parent_store_id = course.store_id
        """).fetchall()
        self.assertEqual(
            book, [("B", "00001234", "<p>说明</p>", "<p>简介 &amp; 说明</p>")]
        )
        periods = self.db.execute(f"""
            SELECT syllabus.documents, period.period,
                typeof(period.period), period.nameZh
            FROM {TABLE}_syllabus AS syllabus
            JOIN {TABLE}_syllabus_periods AS period
                ON period.parent_store_id = syllabus.store_id
            ORDER BY period.position
        """).fetchall()
        self.assertEqual(
            periods,
            [
                (syllabus["documents"], 1.5, "real", "设计型"),
                (syllabus["documents"], 2, "integer", "验证型"),
            ],
        )
        old = datetime.now(UTC) - timedelta(days=15)
        self.db.execute(
            f"UPDATE upstream_fetches SET fetched_at=? WHERE id IN "
            f"(SELECT fetch_id FROM {TABLE} WHERE code='C')",
            (old.isoformat(),),
        )
        self.profiles["C"]["name"]["cn"] = "更新详情"
        await self.refresh()
        self.assertEqual(self.requests, [["C"]])
        self.index[1], self.profiles["B"] = summary("B", "更新"), profile("B")
        await self.refresh()
        self.assertEqual(self.requests, [["B"]])
        for suffix in ("desc", "textbooks", "syllabus", "syllabus_periods"):
            with self.subTest(descendant=suffix):
                (count,) = self.db.execute(
                    f"SELECT count(*) FROM {TABLE}_{suffix}"
                ).fetchone()
                self.assertEqual(count, 0)
        await self.refresh()
        self.assertEqual(self.requests, [])

    async def test_confirmed_inactive_omission_and_invalid_responses(self):
        self.index[2] = summary("C", valid=False)
        del self.profiles["C"]
        self.omit.add("B")
        await self.refresh()
        self.assertEqual(set(self.saved()), {"001512", "B"})
        original = self.saved()
        await self.refresh()
        self.assertEqual(self.requests, [])
        self.index[0] = summary("001512", "更新")
        del self.profiles["001512"]
        cases = {
            "Active public course": None,
            "unexpected": [profile("UNKNOWN")],
            "validation error": {"invalid": True},
        }
        for message, response in cases.items():
            self.override = response
            with self.assertRaisesRegex(ValueError, message):
                await self.refresh()
            self.assertEqual(self.saved(), original)

    async def test_smaller_index_requires_corroboration_and_bounded_probes(self):
        base = self.index.copy()
        extras = [f"OLD{i:02d}" for i in range(20)]
        self.index.extend(map(summary, extras))
        self.profiles.update((code, profile(code)) for code in extras)
        await self.refresh()
        original = self.saved()
        for index, message in (
            ([], "empty index"),
            (base + [summary("C", "冲突")], "Conflicting"),
        ):
            self.index = index
            with self.assertRaisesRegex(ValueError, message):
                await self.refresh()
            self.assertEqual(self.saved(), original)
        self.index = base
        self.rest[extras[0]] = [summary(extras[0])]
        with self.assertRaisesRegex(ValueError, "Keyword search still returns"):
            await self.refresh()
        self.rest.clear()
        self.index_reads = [base, base[:-1]]
        with self.assertRaisesRegex(ValueError, "rechecked public index differs"):
            await self.refresh()
        self.probes.clear()
        await self.refresh()
        self.assertEqual((len(self.probes), self.requests), (8, []))
        self.assertEqual(set(self.saved()), {"001512", "B", "C"})
