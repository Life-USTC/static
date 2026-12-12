"""Store the searchable archive from Young's student-facing ended list."""

import json

from pydantic import BaseModel, ConfigDict, JsonValue
from sqlalchemy import Column, ForeignKey, Integer, Text

from src.sqlite_store import SQLiteModelStore

TITLE_HISTORY_SOURCE = "young_student_title_history"
TITLE_HISTORY_FILTER = "%"
STUDENT_ENDED_STATUS = {"28", "30", "31", "32", "33", "34", "35"}


class YoungTitleHistory(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    matched_count: int
    records: list[dict[str, JsonValue]]


def is_student_ended_record(row: dict) -> bool:
    lifecycle = str(row.get("itemStatus"))
    approval = str(row.get("examineStatus"))
    identifier = row.get("id")
    name = row.get("itemName")
    return (
        isinstance(identifier, str)
        and bool(identifier)
        and isinstance(name, str)
        and bool(name.strip())
        and str(row.get("delFlag")) == "0"
        and str(row.get("putaway")) == "0"
        and str(row.get("applyStatus")) == "28"
        and lifecycle in STUDENT_ENDED_STATUS
        and (approval == lifecycle or (lifecycle == "28" and approval == "10"))
    )


def store_young_title_history(
    store: SQLiteModelStore, result: YoungTitleHistory, url: str, synced_at: str
) -> None:
    table = store.register_table(
        TITLE_HISTORY_SOURCE,
        Column("young_id", Text, primary_key=True),
        Column("payload_json", Text, nullable=False),
        Column("fetch_id", Integer, ForeignKey("upstream_fetches.id"), nullable=False),
    )
    store.delete_source_fetches(TITLE_HISTORY_SOURCE)
    fetch = store.record_fetch(
        source=TITLE_HISTORY_SOURCE, method="GET", url=url, fetched_at=synced_at
    )
    if result.records:
        store.session.execute(
            table.insert(),
            [
                {
                    "young_id": row["id"],
                    "payload_json": json.dumps(
                        row, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                    ),
                    "fetch_id": fetch,
                }
                for row in result.records
            ],
        )
    store.put_metadata(
        {
            "young_title_history_matched": result.matched_count,
            "young_title_history_added": len(result.records),
        }
    )
