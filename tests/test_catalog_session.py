import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from src.http import RequestSession
from src.platforms.catalog.api import fetch_semesters_json
from src.platforms.catalog.session import CatalogSession

CATALOG = "https://catalog.ustc.edu.cn"
SEMESTERS = f"{CATALOG}/api/teach/semester/list"
COURSE_DETAILS = f"{CATALOG}/api/teach/course/infos"
SEMESTER_LIST = [
    {
        "id": 461,
        "nameZh": "2026-2027学年秋季学期",
        "nameEn": "2026-2027 Autumn",
        "code": "2026-2027-1",
        "start": "2026-09-07",
        "end": "2027-01-24",
        "isLast": True,
    }
]


class CatalogSessionTest(unittest.IsolatedAsyncioTestCase):
    async def _client(self, handler) -> httpx.AsyncClient:
        return await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.MockTransport(handler), follow_redirects=True
            )
        )

    async def test_public_catalog_does_not_start_configured_authentication(
        self,
    ) -> None:
        def public(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), SEMESTERS)
            return httpx.Response(200, json=SEMESTER_LIST)

        login = AsyncMock()
        session = CatalogSession(client=await self._client(public), authenticate=login)
        self.assertEqual(await fetch_semesters_json(session), SEMESTER_LIST)
        login.assert_not_awaited()

    async def test_denied_read_post_replays_body_and_keeps_authenticated_client(
        self,
    ) -> None:
        anonymous_requests = []
        authenticated_requests = []

        def denied(request: httpx.Request) -> httpx.Response:
            anonymous_requests.append(request)
            return httpx.Response(401)

        def authorized(request: httpx.Request) -> httpx.Response:
            authenticated_requests.append(request)
            return httpx.Response(
                200, json={"received": request.method, "path": request.url.path}
            )

        authenticated = RequestSession(client=await self._client(authorized), page=None)
        login = AsyncMock(return_value=authenticated)
        session = CatalogSession(
            client=await self._client(denied), authenticate=login, timeout_ms=60_000
        )
        body = {"codes": ["MPAD6452P"]}
        payload = await session.post_json(
            COURSE_DETAILS, data=body, headers={"Accept": "application/json"}
        )
        self.assertEqual(payload["received"], "POST")
        self.assertEqual(
            (await session.get_json(SEMESTERS, timeout=21_000))["received"], "GET"
        )
        self.assertEqual(len(anonymous_requests), 1)
        self.assertEqual(len(authenticated_requests), 2)
        for request in (anonymous_requests[0], authenticated_requests[0]):
            self.assertEqual(str(request.url), COURSE_DETAILS)
            self.assertEqual(request.headers["accept"], "application/json")
            self.assertEqual(json.loads(request.content), body)
            self.assertEqual(request.extensions["timeout"]["read"], 60.0)
        self.assertEqual(authenticated_requests[1].extensions["timeout"]["read"], 21.0)
        login.assert_awaited_once()

    async def test_redirect_to_known_login_uses_same_origin_http_only(
        self,
    ) -> None:
        anonymous_requests = []

        def public(request: httpx.Request) -> httpx.Response:
            anonymous_requests.append(str(request.url))
            self.assertEqual(request.url.host, "catalog.ustc.edu.cn")
            if request.url.path == "/canonical":
                return httpx.Response(
                    302,
                    headers={"location": "https://id.ustc.edu.cn/cas/login"},
                )
            return httpx.Response(301, headers={"location": "/canonical"})

        authorized = await self._client(
            lambda _: httpx.Response(200, json=SEMESTER_LIST)
        )
        login = AsyncMock(return_value=RequestSession(client=authorized, page=None))
        session = CatalogSession(client=await self._client(public), authenticate=login)
        self.assertEqual(await fetch_semesters_json(session), SEMESTER_LIST)
        self.assertEqual(anonymous_requests, [SEMESTERS, f"{CATALOG}/canonical"])
        login.assert_awaited_once()

    async def test_concurrent_denials_share_one_login(self) -> None:
        both_denied = asyncio.Event()
        number_denied = 0

        def denied(_: httpx.Request) -> httpx.Response:
            nonlocal number_denied
            number_denied += 1
            if number_denied == 2:
                both_denied.set()
            return httpx.Response(403)

        client = await self._client(lambda _: httpx.Response(200, json=SEMESTER_LIST))

        async def authenticate() -> RequestSession:
            await both_denied.wait()
            return RequestSession(client=client, page=None)

        login = AsyncMock(side_effect=authenticate)
        session = CatalogSession(client=await self._client(denied), authenticate=login)
        results = await asyncio.wait_for(
            asyncio.gather(
                fetch_semesters_json(session), fetch_semesters_json(session)
            ),
            timeout=5,
        )
        self.assertEqual(results, [SEMESTER_LIST, SEMESTER_LIST])
        login.assert_awaited_once()

    async def test_failed_login_is_not_restarted_for_another_denial(self) -> None:
        login = AsyncMock(side_effect=TimeoutError("offline login timeout"))
        session = CatalogSession(
            client=await self._client(lambda _: httpx.Response(401)),
            authenticate=login,
        )
        results = await asyncio.gather(
            fetch_semesters_json(session),
            fetch_semesters_json(session),
            return_exceptions=True,
        )
        self.assertTrue(
            all(
                isinstance(result, RuntimeError)
                and isinstance(result.__cause__, TimeoutError)
                for result in results
            )
        )
        login.assert_awaited_once()

    async def test_transient_data_retry_does_not_trigger_login(self) -> None:
        requests = 0

        def public(_: httpx.Request) -> httpx.Response:
            nonlocal requests
            requests += 1
            if requests == 1:
                return httpx.Response(503)
            return httpx.Response(200, json=SEMESTER_LIST)

        login = AsyncMock()
        session = CatalogSession(client=await self._client(public), authenticate=login)
        with patch("src.http.retry_delay", return_value=0):
            self.assertEqual(
                await session.get_json(SEMESTERS, transient_retries=1), SEMESTER_LIST
            )
        self.assertEqual(requests, 2)
        login.assert_not_awaited()

    async def test_http_error_without_credentials_preserves_status_behavior(
        self,
    ) -> None:
        session = CatalogSession(
            client=await self._client(lambda _: httpx.Response(403))
        )
        with self.assertRaises(httpx.HTTPStatusError) as error:
            await session.get(SEMESTERS)
        self.assertEqual(error.exception.response.status_code, 403)
        self.assertEqual(
            (await session.get(SEMESTERS, fail_on_status_code=False)).status, 403
        )

    async def test_does_not_replay_an_unknown_post_after_denial(self) -> None:
        login = AsyncMock()
        session = CatalogSession(
            client=await self._client(lambda _: httpx.Response(401)),
            authenticate=login,
        )
        with self.assertRaises(httpx.HTTPStatusError):
            await session.post_json(f"{CATALOG}/unrecognized", data={"value": 1})
        login.assert_not_awaited()

    async def test_cross_origin_redirect_never_receives_authenticated_request(
        self,
    ) -> None:
        authenticated_hosts = []

        def authorized(request: httpx.Request) -> httpx.Response:
            authenticated_hosts.append(request.url.host)
            if request.url.path.endswith("/semester/list"):
                return httpx.Response(200, json=SEMESTER_LIST)
            return httpx.Response(
                307, headers={"location": "https://unrelated.ustc.edu.cn/"}
            )

        client = await self._client(authorized)
        client.cookies.set("session", "fixture", domain=".ustc.edu.cn")
        login = AsyncMock(return_value=RequestSession(client=client, page=None))
        session = CatalogSession(
            client=await self._client(lambda _: httpx.Response(401)),
            authenticate=login,
        )
        await fetch_semesters_json(session)
        with self.assertRaises(httpx.HTTPStatusError):
            await session.get(f"{CATALOG}/off-site")
        with self.assertRaises(ValueError):
            await session.get("https://unrelated.ustc.edu.cn/")
        self.assertEqual(authenticated_hosts, ["catalog.ustc.edu.cn"] * 2)
        login.assert_awaited_once()
