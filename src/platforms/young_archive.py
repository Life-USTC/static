"""Discover previously published series by ID from Life-USTC's public catalog."""

import asyncio
import logging
from typing import Any

import httpx

LIFE_USTC_YOUNG_URL = "https://life-ustc.tiankaima.dev/api/catalog/young-events"
PAGE_SIZE = 100
MAX_PAGES = 1000
logger = logging.getLogger(__name__)


async def _published_series_ids(client: httpx.AsyncClient) -> set[str]:
    identifiers: set[str] = set()
    expected = None
    page_no = 1
    while True:
        response = await client.get(
            LIFE_USTC_YOUNG_URL,
            params={"category": "系列项目", "page": page_no, "pageSize": PAGE_SIZE},
        )
        response.raise_for_status()
        data: Any = response.json()
        if not isinstance(data, dict):
            raise ValueError("Invalid published Young series page")
        pagination = data.get("pagination")
        meta = data.get("meta")
        records = data.get("data")
        if not isinstance(pagination, dict) or not isinstance(meta, dict):
            raise ValueError("Published Young series page has no pagination")
        source = meta.get("source")
        synced_at = source.get("lastSyncedAt") if isinstance(source, dict) else None
        total = pagination.get("total")
        pages = pagination.get("totalPages")
        if (
            not isinstance(records, list)
            or not isinstance(synced_at, str)
            or not synced_at
            or not isinstance(total, int)
            or total < 0
            or not isinstance(pages, int)
            or not 0 <= pages <= MAX_PAGES
            or (total and pages != (total + PAGE_SIZE - 1) // PAGE_SIZE)
            or pagination.get("page") != page_no
            or pagination.get("pageSize") != PAGE_SIZE
            or len(records) != min(PAGE_SIZE, max(0, total - (page_no - 1) * PAGE_SIZE))
        ):
            raise ValueError("Invalid published Young series page metadata")
        version = total, pages, synced_at
        if expected is not None and expected != version:
            raise ValueError("Published Young series changed during pagination")
        expected = version
        for row in records:
            if not isinstance(row, dict):
                raise ValueError("Invalid published Young series row")
            identifier = row.get("youngId")
            if (
                row.get("categoryCode") != "1"
                or not isinstance(identifier, str)
                or not identifier
                or identifier in identifiers
            ):
                raise ValueError("Invalid published Young series ID")
            identifiers.add(identifier)
        if page_no >= pages:
            if len(identifiers) != total:
                raise ValueError(
                    "Published Young series count does not match pagination"
                )
            return identifiers
        page_no += 1


async def published_young_series_ids() -> set[str]:
    # This optional ID-only index is independent of the school login. Never
    # send a school token to it, and keep the current school lists usable on failure.
    try:
        async with (
            asyncio.timeout(45),
            httpx.AsyncClient(
                timeout=12,
                follow_redirects=False,
                headers={"User-Agent": "Life-USTC/static"},
            ) as client,
        ):
            return await _published_series_ids(client)
    except (httpx.HTTPError, TimeoutError, ValueError) as error:
        logger.warning(
            "Young published-series index unavailable: %s", type(error).__name__
        )
        return set()
