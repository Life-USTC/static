import json

from src.http import RequestSession
from src.models.api.catalog_api_teach_semester_list import (
    TeachSemesterListResponse,
)
from src.models.semester import Semester
from src.school_core import request_json
from src.utils.tools import raw_date_to_unix_timestamp


async def fetch_semesters_json(session: RequestSession) -> list[dict]:
    return await request_json(session, "catalog.semesters")


def parse_semesters(payload: list[dict]) -> list[Semester]:
    parsed = TeachSemesterListResponse.model_validate(payload)

    result = []
    for item in parsed.root or []:
        if not item:
            continue
        start_date = raw_date_to_unix_timestamp(item.start) if item.start else 0
        end_date = raw_date_to_unix_timestamp(item.end) if item.end else 0
        result.append(
            Semester(
                id=str(item.id) if item.id is not None else "",
                name=item.nameZh or "",
                startDate=start_date,
                endDate=end_date,
            )
        )
    return result


async def fetch_departments_json(session: RequestSession) -> list[dict]:
    return await request_json(session, "catalog.departments")


async def fetch_courses_json(session: RequestSession, semester_id: str) -> list[dict]:
    return await request_json(
        session,
        "catalog.lessons",
        {"semester": semester_id},
        timeout=60_000,
        transient_retries=0,
    )


async def fetch_exams_json(
    session: RequestSession, semester_id: str, **request_kwargs
) -> list[dict]:
    return await request_json(
        session, "catalog.exams", {"semester": semester_id}, **request_kwargs
    )


def catalog_json(value: object, *, sort_keys=False) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
        sort_keys=sort_keys,
    )
