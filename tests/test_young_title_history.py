import json
from unittest import IsolatedAsyncioTestCase

import httpx
from sqlalchemy import select

from src.http import RequestSession
from src.platforms.young import _fetch_young_event_list
from src.platforms.young_series import young_catalog_fields
from src.platforms.young_title_history import (
    TITLE_HISTORY_SOURCE,
    YoungTitleHistory,
    is_student_ended_record,
    store_young_title_history,
)
from src.sqlite_store import SQLiteModelStore


class YoungTitleHistoryTest(IsolatedAsyncioTestCase):
    async def test_paginates_the_student_ended_title_filter(self):
        pages = []

        def respond(request: httpx.Request):
            self.assertTrue(request.url.path.endswith("/mobile/item/endList"))
            self.assertEqual(request.url.params["itemName"], "%")
            page = int(request.url.params["pageNo"])
            pages.append(page)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": {"records": [{"id": f"old-{page}"}], "total": 2},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            actual = await _fetch_young_event_list(
                RequestSession(client=client, page=None),
                endpoint="ended",
                page_size=1,
                title="%",
            )
        self.assertEqual(pages, [1, 2])
        self.assertEqual(
            actual["result"]["records"], [{"id": "old-1"}, {"id": "old-2"}]
        )

    def test_public_scope_and_history_storage(self):
        row = {
            "id": "old",
            "itemName": "Published activity",
            "itemStatus": 28,
            "applyStatus": 28,
            "examineStatus": 10,
            "delFlag": 0,
            "putaway": "0",
            "businessDeptId": "school-unit",
            "businessDeptName": "Published school unit",
            "bussinessDeptName": "Previous school unit label",
            "processInstanceId": "private",
        }
        self.assertTrue(is_student_ended_record(row))
        self.assertFalse(is_student_ended_record(row | {"putaway": "1"}))
        self.assertFalse(is_student_ended_record(row | {"examineStatus": -1}))
        self.assertFalse(is_student_ended_record(row | {"applyStatus": 26}))
        data = young_catalog_fields(row)
        self.assertNotIn("processInstanceId", data)
        store = SQLiteModelStore(":memory:")
        try:
            with store.transaction():
                store_young_title_history(
                    store,
                    YoungTitleHistory(matched_count=5, records=[data]),
                    "https://young.ustc.edu.cn/mobile/item/endList?itemName=%25",
                    "2026-12-05T00:00:00+00:00",
                )
                table = store.table(TITLE_HISTORY_SOURCE)
                self.assertEqual(store.session.scalar(select(table.c.young_id)), "old")
                payload = store.session.scalar(select(table.c.payload_json))
                assert payload is not None
                saved = json.loads(payload)
                self.assertEqual(saved["businessDeptId"], "school-unit")
                self.assertEqual(saved["businessDeptName"], "Published school unit")
                self.assertEqual(
                    saved["bussinessDeptName"], "Previous school unit label"
                )
                self.assertNotIn("processInstanceId", saved)
                fetches = store.table("upstream_fetches")
                self.assertEqual(
                    store.session.scalar(select(fetches.c.fetched_at)),
                    "2026-12-05T00:00:00+00:00",
                )
                store_young_title_history(
                    store,
                    YoungTitleHistory(matched_count=1, records=[]),
                    "https://young.ustc.edu.cn/mobile/item/endList?itemName=%25",
                    "2026-12-06T00:00:00+00:00",
                )
                self.assertIsNone(store.session.scalar(select(table.c.young_id)))
                self.assertEqual(
                    store.session.scalar(select(fetches.c.fetched_at)),
                    "2026-12-06T00:00:00+00:00",
                )
        finally:
            store.close()
