import json
import unittest
from unittest.mock import patch

from sqlalchemy import select

from src.platforms.young_series import (
    SERIES_SOURCE,
    YoungSeriesResult,
    _student_sessions,
    apply_young_series,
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
            finally:
                store.close()
