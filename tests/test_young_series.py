import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import select

from src.http import RequestSession
from src.platforms.young_series import (
    SERIES_FETCH_CONCURRENCY,
    SERIES_FETCH_INTERVAL,
    SERIES_SOURCE,
    YoungSeriesResult,
    _student_sessions,
    apply_young_series,
    fetch_young_series,
)
from src.sqlite_store import SQLiteModelStore


class YoungSeriesTest(unittest.TestCase):
    def test_expands_student_sessions_without_workflow_fields(self):
        records = [
            {
                "id": "child",
                "pid": "parent",
                "itemName": "Session",
                "itemStatus": 30,
                "businessDeptId": "school-unit",
                "bussinessDeptName": "Published school unit",
                "canGivenHours": True,
                "processInstanceId": "internal",
                "itemPlaceDTO": {
                    "places": [{"placeInfo": "3A102", "linkMan": "internal"}]
                },
            },
            {"id": "draft", "pid": "parent", "itemStatus": -2},
            {"id": "rejected", "pid": "parent", "itemStatus": 6, "examineStatus": -1},
            {"id": "deleted", "pid": "parent", "delFlag": 1},
        ]
        self.assertEqual(
            _student_sessions({"success": True, "result": records}, "parent"),
            [
                {
                    "id": "child",
                    "pid": "parent",
                    "itemName": "Session",
                    "itemStatus": 30,
                    "businessDeptId": "school-unit",
                    "bussinessDeptName": "Published school unit",
                    "itemPlaceDTO": {"places": [{"placeInfo": "3A102"}]},
                }
            ],
        )
        with self.assertRaisesRegex(ValueError, "different parent"):
            _student_sessions({"success": True, "result": records}, "other")

    def test_partial_series_refresh_only_replaces_successful_parents(self):
        with patch(
            "src.platforms.young_series.decide_sync",
            return_value={"api_url": "https://young.ustc.edu.cn/api/"},
        ):
            store = SQLiteModelStore(":memory:")
            try:
                with store.transaction():
                    apply_young_series(
                        store,
                        YoungSeriesResult(
                            parents={
                                "one": [{"id": "session-one", "pid": "one"}],
                                "two": [{"id": "session-two", "pid": "two"}],
                            },
                            failed_count=0,
                        ),
                        "2026-12-05T00:00:00+00:00",
                    )
                    remaining = apply_young_series(
                        store,
                        YoungSeriesResult(parents={"one": []}, failed_count=1),
                        "2026-12-06T00:00:00+00:00",
                    )
                    self.assertEqual(remaining, [{"id": "session-two", "pid": "two"}])
                    table = store.table(SERIES_SOURCE)
                    [(payload,)] = store.session.execute(select(table.c.payload_json))
                    self.assertEqual(json.loads(payload)["id"], "session-two")
                    fetches = store.table("upstream_fetches")
                    self.assertCountEqual(
                        store.session.execute(
                            select(fetches.c.context, fetches.c.fetched_at)
                        ).all(),
                        [
                            ("parent_id=one", "2026-12-06T00:00:00+00:00"),
                            ("parent_id=two", "2026-12-05T00:00:00+00:00"),
                        ],
                    )
            finally:
                store.close()


class YoungSeriesArchiveTest(unittest.IsolatedAsyncioTestCase):
    async def test_series_requests_use_bounded_parallelism(self):
        async with httpx.AsyncClient() as client:
            with (
                patch(
                    "src.platforms.young_series.decide",
                    new=AsyncMock(
                        return_value={"api_url": "https://young.ustc.edu.cn/api/"}
                    ),
                ),
                patch(
                    "src.platforms.young_series.fetch_in_batches",
                    new=AsyncMock(return_value=[("parent", [])]),
                ) as batches,
            ):
                result = await fetch_young_series(
                    RequestSession(client=client, page=None),
                    [{"id": "parent", "itemCategory": "1"}],
                )

        assert result is not None
        batches.assert_awaited_once()
        assert batches.await_args is not None
        _, parent_ids, concurrency, interval = batches.await_args.args
        self.assertEqual(parent_ids, ["parent"])
        self.assertEqual(concurrency, SERIES_FETCH_CONCURRENCY)
        self.assertEqual(interval, SERIES_FETCH_INTERVAL)

    async def test_archived_parent_requires_matching_visible_school_detail(self):
        seen = []

        def respond(request: httpx.Request) -> httpx.Response:
            parent = request.url.params["id"]
            details = request.url.path.endswith("/queryById")
            seen.append((parent, details))
            if details:
                row = {
                    "id": parent,
                    "itemCategory": "1",
                    "delFlag": 0,
                    "putaway": "1" if parent == "withdrawn" else "0",
                    "itemStatus": 40,
                    "examineStatus": 40,
                }
            else:
                row = [{"id": "child-" + parent, "pid": parent, "itemStatus": 34}]
            return httpx.Response(200, json={"success": True, "result": row})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch(
                "src.platforms.young_series.decide",
                new=AsyncMock(
                    return_value={"api_url": "https://young.ustc.edu.cn/api/"}
                ),
            ):
                result = await fetch_young_series(
                    RequestSession(client=client, page=None),
                    [{"id": "current", "itemCategory": "1"}],
                    published_parent_ids={"current", "old", "withdrawn"},
                )
        assert result is not None
        self.assertEqual(set(result.parents), {"current", "old"})
        self.assertEqual(result.archived_checked, 2)
        self.assertEqual(result.archived_with_sessions, 1)
        self.assertEqual(result.failed_count, 1)
        self.assertNotIn(("current", True), seen)
        self.assertEqual(seen.count(("current", False)), 1)
