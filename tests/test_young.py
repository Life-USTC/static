import asyncio
import copy
import hashlib
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from main import _run_builders
from src.http import RequestSession
from src.platforms.young import (
    SNAPSHOT_FILENAME,
    YOUNG_ACTIVE_ENDPOINT,
    YOUNG_ENDED_ENDPOINT,
    YOUNG_ENDED_SOURCE,
    YOUNG_EVENT_PAYLOADS,
    YOUNG_NAMES_SOURCE,
    YoungReferencedNames,
    YoungResult,
    _fetch_young_event_list,
    _fetch_young_referenced_names,
    _prepare_young_session,
    _referenced_tree_names,
    _refresh_young_referenced_names,
    _store_young_event_payload,
    _young_api_url,
    _young_referenced_ids,
    apply_young,
    collect_young,
    make_young_events,
)
from src.sqlite_store import SQLiteModelStore
from tests.fixtures.catalog_cache import seed_catalog_cache
from tools.verify_build import BUILDER_NAMES, verify_build


def _payload(records: list[dict[str, object]], *, total: int | None = None):
    return {
        "success": True,
        "result": {
            "records": copy.deepcopy(records),
            "total": len(records) if total is None else total,
        },
    }


class FakeYoungSession:
    def __init__(
        self,
        pages: dict[str, list[dict[str, object]]],
        *,
        fail_endpoint: str | None = None,
        page=None,
    ) -> None:
        self.pages = pages
        self.fail_endpoint = fail_endpoint
        self.page = None
        self.client = page.client if page is not None else None
        self.timeout_ms = 1_000
        self.calls: list[tuple[str, int, int]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        if self.client is not None:
            await self.client.aclose()
        return False

    async def get_json(self, url: str):
        parsed = urlsplit(url)
        endpoint = {
            "/mobile/item/enrolmentList": YOUNG_ACTIVE_ENDPOINT,
            "/mobile/item/endList": YOUNG_ENDED_ENDPOINT,
        }[parsed.path.removeprefix("/login/wisdom-group-learning-bg")]
        params = parse_qs(parsed.query)
        page_no = int(params["pageNo"][0])
        page_size = int(params["pageSize"][0])
        self.calls.append((endpoint, page_no, page_size))
        if endpoint == self.fail_endpoint:
            raise RuntimeError("upstream unavailable")
        endpoint_pages = self.pages[endpoint]
        if page_no > len(endpoint_pages):
            raise AssertionError(f"unexpected page {page_no} for {endpoint}")
        return copy.deepcopy(endpoint_pages[page_no - 1])


class YoungEventStoreTest(unittest.TestCase):
    def test_stores_exact_event_json_and_removes_it_with_the_source_fetch(self):
        record: dict[str, object] = {
            "id": "ended-1",
            "itemLimitNum": 8,
            "canSubmitWork": False,
            "nullable": None,
            "emptyList": [],
            "emptyObject": {},
            "nested": {"enabled": True, "values": ["008", 8, None]},
        }
        store = SQLiteModelStore(":memory:")
        try:
            with store.transaction():
                _store_young_event_payload(
                    store,
                    source=YOUNG_ENDED_SOURCE,
                    endpoint=YOUNG_ENDED_ENDPOINT,
                    payload=_payload([record]),
                    list_type="ended",
                    page_size=10,
                    synced_at="2026-01-01T00:00:00+00:00",
                )
            raw_events = store.table(YOUNG_EVENT_PAYLOADS)
            raw_json = store.session.execute(
                select(raw_events.c.payload_json)
            ).scalar_one()
            self.assertEqual(json.loads(raw_json), record)
            self.assertIs(json.loads(raw_json)["canSubmitWork"], False)

            with store.transaction():
                store.delete_source_fetches(YOUNG_ENDED_SOURCE)
            self.assertEqual(store.session.execute(select(raw_events)).all(), [])
        finally:
            store.close()

    def test_store_young_event_payload_records_fetch_and_metadata(self) -> None:
        store = SQLiteModelStore(":memory:")
        try:
            count = _store_young_event_payload(
                store,
                source=YOUNG_ENDED_SOURCE,
                endpoint=YOUNG_ENDED_ENDPOINT,
                payload={
                    "success": True,
                    "result": {
                        "total": 2,
                        "records": [
                            {"id": "ended-1", "itemName": "Ended 1"},
                            {"id": "ended-2", "itemName": "Ended 2"},
                        ],
                    },
                },
                list_type="ended",
                page_size=3000,
                synced_at="2026-01-01T00:00:00+00:00",
            )

            fetch = store.conn.execute(
                """
                SELECT source, method, context
                FROM upstream_fetches
                """
            ).fetchone()
            metadata = dict(store.conn.execute("SELECT key, value FROM metadata"))
        finally:
            store.close()

        self.assertEqual(count, 2)
        self.assertEqual(
            fetch,
            (YOUNG_ENDED_SOURCE, "GET", "list_type=ended&page_size=3000"),
        )
        self.assertEqual(metadata[f"{YOUNG_ENDED_SOURCE}_record_count"], "2")
        self.assertEqual(metadata[f"{YOUNG_ENDED_SOURCE}_total"], "2")


class YoungEventFetchTest(unittest.IsolatedAsyncioTestCase):
    async def test_fetches_pages_until_all_records_are_loaded(self) -> None:
        requested_pages = []

        async def get_json(url: str):
            page_no = int(parse_qs(urlsplit(url).query)["pageNo"][0])
            requested_pages.append(page_no)
            records = [{"id": "1"}, {"id": "2"}] if page_no == 1 else [{"id": "3"}]
            return {
                "success": True,
                "result": {
                    "records": records,
                    "total": 3,
                    "size": 2,
                    "current": page_no,
                    "pages": 2,
                },
            }

        payload = await _fetch_young_event_list(
            Mock(spec=RequestSession, get_json=get_json),
            endpoint=YOUNG_ENDED_ENDPOINT,
            page_size=2,
        )

        self.assertEqual(
            [record["id"] for record in payload["result"]["records"]],
            ["1", "2", "3"],
        )
        self.assertEqual(requested_pages, [1, 2])

    async def test_rejects_a_page_that_ends_before_total(self) -> None:
        session = FakeYoungSession(
            {
                YOUNG_ENDED_ENDPOINT: [
                    _payload([{"id": "1"}, {"id": "2"}], total=3),
                    _payload([], total=3),
                ]
            }
        )

        with self.assertRaises(ValueError):
            await _fetch_young_event_list(
                session,
                endpoint=YOUNG_ENDED_ENDPOINT,
                page_size=2,
            )

    async def test_rejects_malformed_records_in_a_page(self) -> None:
        session = FakeYoungSession(
            {
                YOUNG_ENDED_ENDPOINT: [
                    {
                        "success": True,
                        "result": {
                            "records": [{"id": "1"}, "not a record"],
                            "total": 2,
                        },
                    }
                ]
            }
        )

        with self.assertRaises(TypeError):
            await _fetch_young_event_list(
                session,
                endpoint=YOUNG_ENDED_ENDPOINT,
                page_size=2,
            )

    def test_young_api_url_encodes_plain_query_params(self) -> None:
        self.assertEqual(
            _young_api_url(YOUNG_ENDED_ENDPOINT, {"pageNo": 1, "pageSize": 3000}),
            "https://young.ustc.edu.cn/login/wisdom-group-learning-bg"
            "/mobile/item/endList?pageNo=1&pageSize=3000",
        )


@patch(
    "src.platforms.young.published_young_series_ids", new=AsyncMock(return_value=set())
)
@patch(
    "src.platforms.young._fetch_young_title_search", new=AsyncMock(return_value=None)
)
class YoungEventRefreshTest(unittest.IsolatedAsyncioTestCase):
    def _write_snapshot(
        self,
        path: Path,
        *,
        item_name: str,
        young_synced_at: str | None = None,
    ) -> None:
        store = SQLiteModelStore(path)
        try:
            _store_young_event_payload(
                store,
                source=YOUNG_ENDED_SOURCE,
                endpoint=YOUNG_ENDED_ENDPOINT,
                payload=_payload([{"id": "ended-1", "itemName": item_name}]),
                list_type="ended",
                page_size=3000,
                synced_at=young_synced_at or "2026-01-01T00:00:00+00:00",
            )
            store.put_metadata(
                {
                    "young_events_mode": "full",
                    **(
                        {"young_events_synced_at": young_synced_at}
                        if young_synced_at is not None
                        else {}
                    ),
                }
            )
        finally:
            store.close()

    async def test_refreshes_ended_content_when_total_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            build_dir = Path(temporary_dir)
            snapshot_path = build_dir / SNAPSHOT_FILENAME
            self._write_snapshot(snapshot_path, item_name="old name")
            session = FakeYoungSession(
                {
                    YOUNG_ACTIVE_ENDPOINT: [
                        _payload([{"id": "active-1", "itemName": "Active"}])
                    ],
                    YOUNG_ENDED_ENDPOINT: [
                        _payload([{"id": "ended-1", "itemName": "new name"}])
                    ],
                }
            )

            with (
                patch("src.platforms.young.BUILD_DIR", build_dir),
                patch(
                    "src.platforms.young.USTCSession",
                    lambda **_: session,
                ),
                patch(
                    "src.platforms.young._prepare_young_session",
                    new=AsyncMock(return_value=False),
                ),
            ):
                await make_young_events()

            self.assertEqual(
                session.calls,
                [
                    (YOUNG_ACTIVE_ENDPOINT, 1, 3000),
                    (YOUNG_ENDED_ENDPOINT, 1, 3000),
                ],
            )
            refreshed = SQLiteModelStore(snapshot_path, reset=False)
            try:
                row = refreshed.conn.execute(
                    f"SELECT id, itemName FROM {YOUNG_ENDED_SOURCE}_result_records"
                ).fetchone()
                metadata = dict(
                    refreshed.conn.execute("SELECT key, value FROM metadata")
                )
            finally:
                refreshed.close()
            self.assertEqual(row, ("ended-1", "new name"))
            self.assertEqual(metadata["young_events_mode"], "full")
            synced_at = datetime.fromisoformat(metadata["young_events_synced_at"])
            self.assertIsNotNone(synced_at.tzinfo)
            self.assertEqual(synced_at.utcoffset(), UTC.utcoffset(synced_at))

    async def test_curriculum_only_does_not_bump_young_synced_at(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            snapshot_path = Path(temporary_dir) / SNAPSHOT_FILENAME
            status_path = Path(temporary_dir) / "build-status.json"
            previous_synced_at = "2026-09-14T08:00:00.000000+00:00"
            self._write_snapshot(
                snapshot_path,
                item_name="cached snapshot",
                young_synced_at=previous_synced_at,
            )

            async def curriculum_builder() -> None:
                curriculum_store = SQLiteModelStore(snapshot_path, reset=False)
                curriculum_store.close()

            await _run_builders(
                [("catalog_curriculum", curriculum_builder)],
                status_path=status_path,
            )

            refreshed = SQLiteModelStore(snapshot_path, reset=False)
            try:
                metadata = dict(
                    refreshed.conn.execute("SELECT key, value FROM metadata")
                )
            finally:
                refreshed.close()
            self.assertEqual(
                metadata["young_events_synced_at"],
                previous_synced_at,
            )

    async def test_fetch_failure_preserves_previous_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            build_dir = Path(temporary_dir)
            snapshot_path = build_dir / SNAPSHOT_FILENAME
            previous_synced_at = "2026-09-14T08:00:00.000000+00:00"
            self._write_snapshot(
                snapshot_path,
                item_name="usable snapshot",
                young_synced_at=previous_synced_at,
            )
            previous_bytes = snapshot_path.read_bytes()
            session = FakeYoungSession(
                {
                    YOUNG_ACTIVE_ENDPOINT: [_payload([])],
                    YOUNG_ENDED_ENDPOINT: [],
                },
                fail_endpoint=YOUNG_ENDED_ENDPOINT,
            )

            with (
                patch("src.platforms.young.BUILD_DIR", build_dir),
                patch(
                    "src.platforms.young.USTCSession",
                    lambda **_: session,
                ),
                patch(
                    "src.platforms.young._prepare_young_session",
                    new=AsyncMock(return_value=False),
                ),
                self.assertRaises(RuntimeError),
            ):
                await make_young_events()

            self.assertEqual(snapshot_path.read_bytes(), previous_bytes)
            preserved = SQLiteModelStore(snapshot_path, reset=False)
            try:
                metadata = dict(
                    preserved.conn.execute("SELECT key, value FROM metadata")
                )
            finally:
                preserved.close()
            self.assertEqual(
                metadata["young_events_synced_at"],
                previous_synced_at,
            )


def _organization_node(source_id, title, parent="", children=None):
    node = {
        "id": source_id,
        "key": source_id,
        "value": source_id,
        "title": title,
        "departName": title,
        "parentId": parent,
        "createBy": "PRIVATE_CREATOR_NOT_FOR_PUBLICATION",
        "guideTeachers": "PRIVATE_TEACHER_NOT_FOR_PUBLICATION",
    }
    if children is not None:
        node["children"] = children
    return node


def _organization_payload():
    return {
        "success": True,
        "result": [
            _organization_node(
                "unreferenced-parent",
                "UNREFERENCED_PARENT_NAME",
                children=[
                    _organization_node("one", "Same name", "unreferenced-parent"),
                    _organization_node("two", "Same name", "unreferenced-parent"),
                    _organization_node(
                        "opaque,'\\,Ａ", "Comma,name，kept", "unreferenced-parent"
                    ),
                    _organization_node(
                        "unreferenced-sibling",
                        "UNREFERENCED_SIBLING_NAME",
                        "unreferenced-parent",
                    ),
                ],
            )
        ],
    }


class FakeTreeResponse:
    url = "https://young.ustc.edu.cn/login/wisdom-group-learning-bg/sysdepart/sysDepart/queryTreeList"
    status = 200

    def __init__(self, raw):
        self.raw = raw

    async def body(self):
        return self.raw


class FakeTreeHTTP:
    def __init__(self, fail=False):
        self.fail = fail
        self.raw = json.dumps(_organization_payload(), indent=2).encode()
        self.calls = []
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.handle),
            headers={"x-access-token": "0123456789abcdef0123456789abcdef"},
        )

    def handle(self, request):
        self.calls.append(request)
        if self.fail:
            raise httpx.ConnectError("directory unavailable")
        return httpx.Response(200, content=self.raw)


@patch(
    "src.platforms.young.published_young_series_ids", new=AsyncMock(return_value=set())
)
@patch(
    "src.platforms.young._fetch_young_title_search", new=AsyncMock(return_value=None)
)
class YoungLoginTest(unittest.IsolatedAsyncioTestCase):
    service = "https://young.ustc.edu.cn/login/sc-wisdom-group-learning/"
    exchange = "/login/wisdom-group-learning-bg/cas/client/checkSsoLogin"
    events = "/login/wisdom-group-learning-bg/mobile/item/"

    def cas_response(self, request: httpx.Request) -> httpx.Response:
        self.assertNotIn("x-access-token", request.headers)
        match request.url.host, request.url.path:
            case "passport.ustc.edu.cn", "/login":
                self.assertEqual(request.url.params["service"], self.service)
                return httpx.Response(
                    302, headers={"location": "https://id.ustc.edu.cn/cas/login"}
                )
            case "id.ustc.edu.cn", "/cas/login":
                self.assertEqual(request.headers["cookie"], "CASTGC=authenticated")
                return httpx.Response(
                    302, headers={"location": self.service + "?ticket=ST-once"}
                )
            case "young.ustc.edu.cn", "/login/sc-wisdom-group-learning/":
                self.assertEqual(request.url.params["ticket"], "ST-once")
                self.assertNotIn("CASTGC", request.headers.get("cookie", ""))
                return httpx.Response(
                    200, headers={"set-cookie": "candidate=http; Path=/"}
                )
            case _:
                raise AssertionError(
                    f"Unexpected Young login origin: {request.url.host}"
                )

    def token_response(self, request: httpx.Request) -> httpx.Response:
        self.assertEqual(request.url.host, "young.ustc.edu.cn")
        self.assertEqual(request.url.params["service"], self.service)
        self.assertEqual(request.url.params["ticket"], "ST-once")
        self.assertEqual(request.headers["accept"], "application/json")
        self.assertEqual(request.headers["referer"], self.service)
        self.assertNotIn("x-access-token", request.headers)
        self.assertEqual(request.headers["cookie"], "candidate=http")
        return httpx.Response(
            200,
            json={
                "success": True,
                "result": {"token": "0123456789abcdef0123456789abcdef"},
            },
        )

    async def collect_with_session(self, session: RequestSession) -> YoungResult:
        @asynccontextmanager
        async def passport(**_):
            yield session

        with patch("src.platforms.young.USTCSession", passport):
            return await collect_young()

    async def test_http_login_reads_events_and_tree(self):
        requests = []

        def response(request):
            if request.url.path == self.exchange:
                requests.append("exchange")
                return self.token_response(request)
            if request.url.path.endswith("/queryTreeList"):
                requests.append("tree")
                self.assertEqual(
                    request.headers["x-access-token"],
                    "0123456789abcdef0123456789abcdef",
                )
                return httpx.Response(200, json=_organization_payload())
            if request.url.path.startswith(self.events):
                requests.append("events")
                self.assertEqual(
                    request.headers["x-access-token"],
                    "0123456789abcdef0123456789abcdef",
                )
                return httpx.Response(
                    200,
                    json=_payload(
                        [{"id": "event", "organizer": ["one"], "sponsor": ""}]
                        if request.url.path.endswith("/enrolmentList")
                        else []
                    ),
                )
            return self.cas_response(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(response), follow_redirects=True
        ) as client:
            client.cookies.set("CASTGC", "authenticated", domain="id.ustc.edu.cn")
            result = await self.collect_with_session(
                RequestSession(client=client, page=None)
            )
        self.assertEqual(requests, ["exchange", "events", "events", "tree"])
        self.assertFalse(result.names_fetch_failed)
        assert result.names is not None
        self.assertEqual(result.names.names, {"one": "Same name"})

    async def test_exchange_timeout_starts_a_new_cas_flow(self):
        attempts = 0

        def response(request):
            nonlocal attempts
            if request.url.host == "id.ustc.edu.cn":
                attempts += 1
            if request.url.path == self.exchange:
                if attempts == 1:
                    raise httpx.ReadTimeout("exchange")
                return self.token_response(request)
            if request.url.host == "young.ustc.edu.cn":
                self.assertNotIn("candidate", request.headers.get("cookie", ""))
            return self.cas_response(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            client.cookies.set("CASTGC", "authenticated", domain="id.ustc.edu.cn")
            self.assertTrue(
                await _prepare_young_session(RequestSession(client=client, page=None))
            )
        self.assertEqual(attempts, 2)

    async def test_exchange_redirect_fails_without_fallback(self):
        def response(request):
            if request.url.path == self.exchange:
                return httpx.Response(
                    302, headers={"location": "https://outside.invalid/"}
                )
            return self.cas_response(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            client.cookies.set("CASTGC", "authenticated", domain="id.ustc.edu.cn")
            with self.assertRaisesRegex(RuntimeError, "Young rejected"):
                await _prepare_young_session(RequestSession(client=client, page=None))
            self.assertNotIn("candidate", client.cookies)
            self.assertNotIn("x-access-token", client.headers)

    async def test_event_redirect_cannot_forward_the_young_token(self) -> None:
        def response(request: httpx.Request) -> httpx.Response:
            if request.url.path == self.exchange:
                return self.token_response(request)
            if request.url.path.startswith(self.events):
                self.assertEqual(request.url.host, "young.ustc.edu.cn")
                self.assertEqual(
                    request.headers["x-access-token"],
                    "0123456789abcdef0123456789abcdef",
                )
                return httpx.Response(
                    302, headers={"location": "https://outside.invalid/"}
                )
            return self.cas_response(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(response), follow_redirects=True
        ) as client:
            client.cookies.set("CASTGC", "authenticated", domain="id.ustc.edu.cn")
            with self.assertRaises(httpx.HTTPStatusError) as caught:
                await self.collect_with_session(
                    RequestSession(client=client, page=None)
                )
            self.assertEqual(caught.exception.response.status_code, 302)


def _names_rows(store):
    return store.conn.execute(
        "SELECT id,title,fetch_id FROM young_referenced_organization_names ORDER BY id"
    ).fetchall()


def _names_metadata(store):
    return dict(
        store.conn.execute(
            "SELECT key,value FROM metadata WHERE key LIKE 'young_names_%'"
        )
    )


def _seed_names(store, names):
    _refresh_young_referenced_names(
        store,
        set(names),
        complete=True,
        observation=YoungReferencedNames(names, "a" * 64, "2030-01-01T00:00:00+00:00"),
        status="unused",
    )


@patch(
    "src.platforms.young.published_young_series_ids", new=AsyncMock(return_value=set())
)
@patch(
    "src.platforms.young._fetch_young_title_search", new=AsyncMock(return_value=None)
)
class YoungReferencedNamesTest(unittest.IsolatedAsyncioTestCase):
    def test_references_keep_opaque_arrays_and_only_split_id_csv(self):
        records = [
            {"organizer": ["opaque,'\\,Ａ", "Case", "Case"], "sponsor": " two ,one"},
            {"organizer": "", "sponsor": []},
        ]
        ids, complete = _young_referenced_ids(records)
        self.assertTrue(complete)
        self.assertEqual(ids, {"opaque,'\\,Ａ", "Case", "one", "two"})
        for value in (None, " ", ",", "a,,b", ["ok", ""], ["ok", 1]):
            with self.subTest(value=value):
                _, complete = _young_referenced_ids(
                    [{"organizer": value, "sponsor": ""}]
                )
                self.assertFalse(complete)

    def test_tree_only_projects_exact_references_without_name_merging(self):
        self.assertEqual(
            _referenced_tree_names(_organization_payload(), {"one", "two", "missing"}),
            {"one": "Same name", "two": "Same name"},
        )
        opaque = "opaque,'\\,Ａ"
        self.assertEqual(
            _referenced_tree_names(_organization_payload(), {opaque}),
            {opaque: "Comma,name，kept"},
        )
        variants = []
        bad = _organization_payload()
        bad["result"][0]["children"][0]["parentId"] = "wrong-parent"
        variants.append(bad)
        bad = _organization_payload()
        bad["result"][0]["children"][0]["key"] = "different-key"
        variants.append(bad)
        bad = _organization_payload()
        bad["result"][0]["children"].append(copy.deepcopy(bad["result"][0]))
        variants.append(bad)
        bad = _organization_payload()
        bad["result"][0]["parentId"] = "one"
        variants.append(bad)
        variants.append({"success": True, "result": []})
        for bad in variants:
            with self.subTest(shape="invalid"), self.assertRaises(ValueError):
                _referenced_tree_names(bad, {"one"})

    async def test_one_real_helper_contract_hashes_original_http_bytes(self):
        page = FakeTreeHTTP()
        session = Mock(
            spec=RequestSession, client=page.client, page=None, timeout_ms=1_000
        )
        observation = await _fetch_young_referenced_names(session, {"one", "two"})
        self.assertEqual(observation.names, {"one": "Same name", "two": "Same name"})
        self.assertEqual(
            observation.response_sha256, hashlib.sha256(page.raw).hexdigest()
        )
        self.assertNotEqual(
            observation.response_sha256,
            hashlib.sha256(json.dumps(json.loads(page.raw)).encode()).hexdigest(),
        )
        self.assertEqual(len(page.calls), 1)
        await page.client.aclose()
        self.assertIsNotNone(datetime.fromisoformat(observation.observed_at).tzinfo)

    def test_positive_names_preserve_referenced_unmatched_provenance(self):
        store = SQLiteModelStore(":memory:")
        try:
            _seed_names(
                store,
                {"one": "old one", "missing": "cached missing", "gone": "old gone"},
            )
            old = {row[0]: row for row in _names_rows(store)}
            _refresh_young_referenced_names(
                store,
                {"one", "missing", "unknown"},
                complete=True,
                observation=YoungReferencedNames(
                    {"one": "new one"}, "b" * 64, "2030-01-02T00:00:00+00:00"
                ),
                status="unused",
            )
            rows = {row[0]: row for row in _names_rows(store)}
            self.assertEqual(set(rows), {"one", "missing"})
            self.assertEqual(rows["missing"], old["missing"])
            self.assertEqual(rows["one"][1], "new one")
            self.assertNotEqual(rows["one"][2], old["one"][2])
            self.assertEqual(
                _names_metadata(store)["young_names_last_attempt"], "partial"
            )
            self.assertCountEqual(
                store.conn.execute(
                    "SELECT source, fetched_at FROM upstream_fetches"
                ).fetchall(),
                [
                    (YOUNG_NAMES_SOURCE, "2030-01-01T00:00:00+00:00"),
                    (YOUNG_NAMES_SOURCE, "2030-01-02T00:00:00+00:00"),
                ],
            )
        finally:
            store.close()

    async def test_partial_references_add_only_known_positives_and_keep_old_cohort(
        self,
    ):
        for cached in (False, True):
            with self.subTest(cached=cached), tempfile.TemporaryDirectory() as tmp:
                build = Path(tmp)
                previous = []
                if cached:
                    store = SQLiteModelStore(build / SNAPSHOT_FILENAME)
                    _seed_names(store, {"one": "old one", "gone": "old gone"})
                    previous = _names_rows(store)
                    store.close()
                page = FakeTreeHTTP()
                session = FakeYoungSession(
                    {
                        YOUNG_ACTIVE_ENDPOINT: [
                            _payload(
                                [
                                    {"id": "partial", "organizer": ["two"]},
                                    {
                                        "id": "unknown-id",
                                        "organizer": "unknown",
                                        "sponsor": "",
                                    },
                                ]
                            )
                        ],
                        YOUNG_ENDED_ENDPOINT: [_payload([])],
                    },
                    page=page,
                )
                with (
                    patch("src.platforms.young.BUILD_DIR", build),
                    patch(
                        "src.platforms.young.USTCSession",
                        lambda session=session, **_: session,
                    ),
                    patch(
                        "src.platforms.young._prepare_young_session",
                        new=AsyncMock(return_value=False),
                    ),
                    self.assertLogs("src.platforms.young", level="INFO") as recorded,
                ):
                    await make_young_events()
                self.assertEqual(len(page.calls), 1)
                self.assertTrue(
                    any(
                        "referenceComplete=False referencedCount=2 "
                        "freshMatchedCount=1 status=partial" in line
                        for line in recorded.output
                    )
                )
                store = SQLiteModelStore(build / SNAPSHOT_FILENAME, reset=False)
                try:
                    rows = {row[0]: row for row in _names_rows(store)}
                    self.assertEqual(set(rows), {row[0] for row in previous} | {"two"})
                    for row in previous:
                        self.assertEqual(rows[row[0]], row)
                    self.assertEqual(rows["two"][1], "Same name")
                    if previous:
                        self.assertNotEqual(rows["two"][2], previous[0][2])
                    metadata = _names_metadata(store)
                    self.assertEqual(metadata["young_names_reference_complete"], "0")
                    self.assertEqual(metadata["young_names_reference_count"], "2")
                    self.assertEqual(metadata["young_names_last_attempt"], "partial")
                    self.assertEqual(
                        metadata["young_names_response_sha256"],
                        hashlib.sha256(page.raw).hexdigest(),
                    )
                    dump = "\n".join(store.conn.iterdump())
                    for forbidden in (
                        "UNREFERENCED_PARENT_NAME",
                        "UNREFERENCED_SIBLING_NAME",
                        "PRIVATE_CREATOR_NOT_FOR_PUBLICATION",
                        "PRIVATE_TEACHER_NOT_FOR_PUBLICATION",
                        "parentId",
                    ):
                        self.assertNotIn(forbidden, dump)
                finally:
                    store.close()

    def test_failed_fresh_write_rolls_back_after_delete_but_keeps_privacy_prune(self):
        store = SQLiteModelStore(":memory:")
        try:
            _seed_names(store, {"one": "old one", "gone": "old gone"})
            old = {row[0]: row for row in _names_rows(store)}
            metadata = _names_metadata(store)
            original = store.put_metadata
            saw_deleted_fetch = False

            def fail_after_orphan_delete(items):
                nonlocal saw_deleted_fetch
                if items.get("young_names_response_sha256") == "b" * 64:
                    saw_deleted_fetch = (
                        store.conn.execute(
                            "SELECT id FROM upstream_fetches WHERE id = ?",
                            (old["one"][2],),
                        ).fetchone()
                        is None
                    )
                    raise RuntimeError(
                        "simulated failure after deleting an orphan fetch"
                    )
                original(items)

            _store_young_event_payload(
                store,
                source=YOUNG_ENDED_SOURCE,
                endpoint=YOUNG_ENDED_ENDPOINT,
                payload=_payload([{"id": "event", "itemName": "new healthy event"}]),
                list_type="ended",
                page_size=3000,
                synced_at="2030-01-02T00:00:00+00:00",
            )
            with patch.object(
                store, "put_metadata", side_effect=fail_after_orphan_delete
            ):
                _refresh_young_referenced_names(
                    store,
                    {"one"},
                    complete=True,
                    observation=YoungReferencedNames(
                        {"one": "new one"}, "b" * 64, "2030-01-02T00:00:00+00:00"
                    ),
                    status="unused",
                )
            self.assertTrue(saw_deleted_fetch)
            self.assertEqual(_names_rows(store), [old["one"]])
            self.assertEqual(
                store.conn.execute(
                    "SELECT source FROM upstream_fetches WHERE id = ?", (old["one"][2],)
                ).fetchone(),
                (YOUNG_NAMES_SOURCE,),
            )
            final = _names_metadata(store)
            self.assertEqual(
                final["young_names_response_sha256"],
                metadata["young_names_response_sha256"],
            )
            self.assertEqual(
                final["young_names_observed_at"], metadata["young_names_observed_at"]
            )
            self.assertEqual(final["young_names_last_attempt"], "write_failed")
            self.assertEqual(
                store.conn.execute(
                    f"SELECT itemName FROM {YOUNG_ENDED_SOURCE}_result_records"
                ).fetchall(),
                [("new healthy event",)],
            )
        finally:
            store.close()

    async def test_successful_public_snapshot_contains_only_referenced_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp)
            opaque = "opaque,'\\,Ａ"
            page = FakeTreeHTTP()
            session = FakeYoungSession(
                {
                    YOUNG_ACTIVE_ENDPOINT: [
                        _payload(
                            [
                                {
                                    "id": "active",
                                    "organizer": ["one", opaque],
                                    "sponsor": "two",
                                }
                            ]
                        )
                    ],
                    YOUNG_ENDED_ENDPOINT: [_payload([])],
                },
                page=page,
            )
            with (
                patch("src.platforms.young.BUILD_DIR", build),
                patch("src.platforms.young.USTCSession", lambda **_: session),
                patch(
                    "src.platforms.young._prepare_young_session",
                    new=AsyncMock(return_value=False),
                ),
            ):
                await make_young_events()
            store = SQLiteModelStore(build / SNAPSHOT_FILENAME, reset=False)
            try:
                self.assertEqual(
                    {row[0]: row[1] for row in _names_rows(store)},
                    {
                        "one": "Same name",
                        "two": "Same name",
                        opaque: "Comma,name，kept",
                    },
                )
                columns = [
                    row[1]
                    for row in store.conn.execute(
                        "PRAGMA table_info(young_referenced_organization_names)"
                    )
                ]
                self.assertEqual(columns, ["id", "title", "fetch_id"])
                dump = "\n".join(store.conn.iterdump())
                for forbidden in [
                    "UNREFERENCED_PARENT_NAME",
                    "UNREFERENCED_SIBLING_NAME",
                    "PRIVATE_CREATOR_NOT_FOR_PUBLICATION",
                    "PRIVATE_TEACHER_NOT_FOR_PUBLICATION",
                    "guideTeachers",
                    "parentId",
                ]:
                    self.assertNotIn(forbidden, dump)
                event_fetches = store.conn.execute(
                    "SELECT source FROM upstream_fetches WHERE source != ?",
                    (YOUNG_NAMES_SOURCE,),
                ).fetchall()
                self.assertEqual(
                    {row[0] for row in event_fetches},
                    {"young_mobile_item_enrolment_list", YOUNG_ENDED_SOURCE},
                )
                metadata = _names_metadata(store)
                self.assertEqual(
                    metadata["young_names_response_sha256"],
                    hashlib.sha256(page.raw).hexdigest(),
                )
                self.assertEqual(metadata["young_names_last_attempt"], "ok")
                accepted = dict(metadata)
            finally:
                store.close()
            # Opening the same SQLite from an unrelated builder cannot advance
            # the dictionary observation or any cached name's provenance.
            unrelated = SQLiteModelStore(build / SNAPSHOT_FILENAME, reset=False)
            self.assertEqual(_names_metadata(unrelated), accepted)
            unrelated.close()

    async def test_bad_directory_keeps_healthy_events_on_cached_and_cold_starts(self):
        for cached in (False, True):
            with self.subTest(cached=cached), tempfile.TemporaryDirectory() as tmp:
                build = Path(tmp)
                before = None
                if cached:
                    store = SQLiteModelStore(build / SNAPSHOT_FILENAME)
                    _seed_names(store, {"one": "cached one", "gone": "must prune"})
                    before = {row[0]: row for row in _names_rows(store)}
                    accepted = _names_metadata(store)
                    store.close()
                session = FakeYoungSession(
                    {
                        YOUNG_ACTIVE_ENDPOINT: [
                            _payload(
                                [
                                    {
                                        "id": "fresh",
                                        "itemName": "healthy event",
                                        "organizer": "one",
                                        "sponsor": "unknown",
                                    }
                                ]
                            )
                        ],
                        YOUNG_ENDED_ENDPOINT: [_payload([])],
                    },
                    page=FakeTreeHTTP(fail=True),
                )
                with (
                    patch("src.platforms.young.BUILD_DIR", build),
                    patch(
                        "src.platforms.young.USTCSession",
                        lambda session=session, **_: session,
                    ),
                    patch(
                        "src.platforms.young._prepare_young_session",
                        new=AsyncMock(return_value=False),
                    ),
                ):
                    await make_young_events()
                store = SQLiteModelStore(build / SNAPSHOT_FILENAME, reset=False)
                try:
                    self.assertEqual(
                        store.conn.execute(
                            "SELECT itemName FROM "
                            "young_mobile_item_enrolment_list_result_records"
                        ).fetchall(),
                        [("healthy event",)],
                    )
                    self.assertEqual(
                        _names_metadata(store)["young_names_last_attempt"],
                        "fetch_failed",
                    )
                    if cached:
                        assert before is not None
                        self.assertEqual(_names_rows(store), [before["one"]])
                        self.assertEqual(
                            _names_metadata(store)["young_names_observed_at"],
                            accepted["young_names_observed_at"],
                        )
                    else:
                        self.assertEqual(_names_rows(store), [])
                        self.assertNotIn(
                            "young_names_observed_at", _names_metadata(store)
                        )
                finally:
                    store.close()

    async def test_real_sqlite_rejection_does_not_publish_the_staged_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp)
            snapshot = build / SNAPSHOT_FILENAME
            store = SQLiteModelStore(snapshot)
            _seed_names(store, {"one": "cached one"})
            store.conn.execute(
                """
                CREATE TRIGGER reject_new_organization_name
                BEFORE INSERT ON young_referenced_organization_names
                BEGIN SELECT RAISE(ABORT, 'synthetic storage rejection'); END
                """
            )
            store.close()
            original = snapshot.read_bytes()
            session = FakeYoungSession(
                {
                    YOUNG_ACTIVE_ENDPOINT: [
                        _payload([{"id": "fresh", "organizer": "one", "sponsor": ""}])
                    ],
                    YOUNG_ENDED_ENDPOINT: [_payload([])],
                },
                page=FakeTreeHTTP(),
            )
            with (
                patch("src.platforms.young.BUILD_DIR", build),
                patch("src.platforms.young.USTCSession", lambda **_: session),
                patch(
                    "src.platforms.young._prepare_young_session",
                    new=AsyncMock(return_value=False),
                ),
                self.assertRaisesRegex(IntegrityError, "storage rejection"),
            ):
                await make_young_events()
            self.assertEqual(snapshot.read_bytes(), original)

    async def test_staged_names_pass_existing_build_verifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = root / "build"
            session = FakeYoungSession(
                {
                    YOUNG_ACTIVE_ENDPOINT: [
                        _payload([{"id": "fresh", "organizer": "one", "sponsor": ""}])
                    ],
                    YOUNG_ENDED_ENDPOINT: [_payload([])],
                },
                page=FakeTreeHTTP(),
            )
            with (
                patch("src.platforms.young.BUILD_DIR", build),
                patch("src.platforms.young.USTCSession", lambda **_: session),
                patch(
                    "src.platforms.young._prepare_young_session",
                    new=AsyncMock(return_value=False),
                ),
            ):
                result = await collect_young()
            self.assertFalse(build.exists())
            staged = result.model_dump_json()
            self.assertNotIn("UNREFERENCED_SIBLING_NAME", staged)
            self.assertNotIn("unreferenced-parent", staged)
            result = YoungResult.model_validate_json(staged)
            store = SQLiteModelStore(build / SNAPSHOT_FILENAME)
            try:
                with store.transaction():
                    apply_young(store, result)
                self.assertEqual(
                    [(identifier, name) for identifier, name, _ in _names_rows(store)],
                    [("one", "Same name")],
                )
            finally:
                store.close()
            schemas = build / "schemas" / "upstream"
            schemas.mkdir(parents=True)
            for index in range(11):
                (schemas / f"schema-{index}.expected.schema.json").write_text("{}")
            (build / "imgs" / "rooms").mkdir(parents=True)
            (build / "imgs" / "rooms" / "3A201.png").write_bytes(b"png")
            (build / "room_maps.json").write_text(
                json.dumps(
                    {
                        "rooms": [
                            {
                                "code": "3A201",
                                "building": "三教主",
                                "floor": "2",
                                "imagePath": "imgs/rooms/3A201.png",
                                "sourceImagePath": "imgs/三教主_02.png",
                            }
                        ]
                    }
                )
            )
            status = build / "build-status.json"
            results = {
                name: {"status": "ok" if name == "young" else "failed"}
                for name in BUILDER_NAMES
            }
            status.write_text(json.dumps({"builders": results}))
            seed_catalog_cache(build / SNAPSHOT_FILENAME)
            verify_build(
                build_dir=build,
                status_path=status,
                diagnostic_dir=root / ".artifacts" / "upstream-contracts",
            )

    async def test_hanging_optional_fetch_is_cancelled_without_blocking_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp)
            store = SQLiteModelStore(build / SNAPSHOT_FILENAME)
            _seed_names(store, {"one": "cached one"})
            previous = _names_rows(store)
            accepted = _names_metadata(store)
            store.close()
            session = FakeYoungSession(
                {
                    YOUNG_ACTIVE_ENDPOINT: [
                        _payload(
                            [
                                {
                                    "id": "fresh",
                                    "itemName": "healthy after cancellation",
                                    "organizer": "one",
                                    "sponsor": "",
                                }
                            ]
                        )
                    ],
                    YOUNG_ENDED_ENDPOINT: [_payload([])],
                }
            )
            session.timeout_ms = 10
            cancelled = False

            async def never_settle(_session, references):
                nonlocal cancelled
                self.assertIs(_session, session)
                self.assertEqual(references, {"one"})
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled = True

            with (
                patch("src.platforms.young.BUILD_DIR", build),
                patch("src.platforms.young.USTCSession", lambda **_: session),
                patch(
                    "src.platforms.young._prepare_young_session",
                    new=AsyncMock(return_value=False),
                ),
                patch(
                    "src.platforms.young._fetch_young_referenced_names",
                    new=never_settle,
                ),
            ):
                await make_young_events()
            self.assertTrue(cancelled)
            refreshed = SQLiteModelStore(build / SNAPSHOT_FILENAME, reset=False)
            try:
                self.assertEqual(_names_rows(refreshed), previous)
                metadata = _names_metadata(refreshed)
                self.assertEqual(metadata["young_names_last_attempt"], "fetch_failed")
                self.assertEqual(
                    metadata["young_names_observed_at"],
                    accepted["young_names_observed_at"],
                )
                self.assertEqual(
                    refreshed.conn.execute(
                        "SELECT itemName FROM "
                        "young_mobile_item_enrolment_list_result_records"
                    ).fetchall(),
                    [("healthy after cancellation",)],
                )
            finally:
                refreshed.close()

    async def test_event_failure_preserves_previous_dictionary_snapshot_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Path(tmp)
            snapshot = build / SNAPSHOT_FILENAME
            store = SQLiteModelStore(snapshot)
            _seed_names(store, {"one": "cached one"})
            store.close()
            before = snapshot.read_bytes()
            page = FakeTreeHTTP()
            session = FakeYoungSession(
                {
                    YOUNG_ACTIVE_ENDPOINT: [_payload([])],
                    YOUNG_ENDED_ENDPOINT: [],
                },
                fail_endpoint=YOUNG_ENDED_ENDPOINT,
                page=page,
            )
            with (
                patch("src.platforms.young.BUILD_DIR", build),
                patch("src.platforms.young.USTCSession", lambda **_: session),
                patch(
                    "src.platforms.young._prepare_young_session",
                    new=AsyncMock(return_value=False),
                ),
                self.assertRaises(RuntimeError),
            ):
                await make_young_events()
            self.assertEqual(snapshot.read_bytes(), before)
            self.assertEqual(page.calls, [])


if __name__ == "__main__":
    unittest.main()
