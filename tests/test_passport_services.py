import os
import unittest
from functools import partial
from unittest.mock import MagicMock, patch

import httpx
from patchright.async_api import BrowserContext, Page

from src.http import RequestSession
from src.platforms.passport import USTCSession
from tests.test_auth import CATALOG_SSO_URL


def catalog_callback(request: httpx.Request) -> httpx.Response:
    match request.url.host, request.url.path:
        case "passport.ustc.edu.cn", "/login":
            return httpx.Response(
                302,
                headers={"location": "https://id.ustc.edu.cn/login?service=catalog"},
            )
        case "id.ustc.edu.cn", "/login":
            return httpx.Response(
                302,
                headers={
                    "location": "https://catalog.ustc.edu.cn/ustc_cas_login?ticket=test"
                },
            )
        case "catalog.ustc.edu.cn", "/ustc_cas_login":
            return httpx.Response(
                302,
                headers={"location": "/", "set-cookie": "ustc_cas_auth=test; Path=/"},
            )
        case "catalog.ustc.edu.cn", "/":
            return httpx.Response(200)
        case _:
            raise AssertionError(f"Unexpected request to {request.url.host}")


class PassportServicesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        with (
            patch("src.platforms.passport.load_dotenv"),
            patch.dict(
                os.environ,
                {
                    "USTC_PASSPORT_USERNAME": "user",
                    "USTC_PASSPORT_PASSWORD": "password",
                },
                clear=True,
            ),
        ):
            self.passport = USTCSession()
        self.page = MagicMock(spec=Page)
        self.page.context = MagicMock(spec=BrowserContext)
        self.passport.page = self.page

    async def test_http_client_preserves_browser_cookie_scope(self) -> None:
        requests: list[httpx.Request] = []
        login_url = "https://auth.example.test/private"
        child_url = "https://child.auth.example.test/private"

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/private/redirect":
                return httpx.Response(302, headers={"location": child_url})
            if str(request.url) == login_url:
                return httpx.Response(
                    200, headers={"set-cookie": "issued=test; Path=/private; Secure"}
                )
            return httpx.Response(200)

        self.passport.context = self.page.context
        self.page.evaluate.return_value = "test"
        browser_cookie = {
            "name": "host",
            "value": "test",
            "domain": "auth.example.test",
            "path": "/private",
            "secure": True,
            "expires": -1,
        }
        self.page.context.cookies.return_value = [
            browser_cookie,
            dict(browser_cookie, name="domain", domain=".example.test"),
            dict(browser_cookie, name="expired", expires=1),
            dict(browser_cookie, name="partitioned", partitionKey="https://other.test"),
            dict(browser_cookie, name="missing_domain", domain=""),
        ]
        with patch(
            "src.platforms.passport.httpx.AsyncClient",
            partial(httpx.AsyncClient, transport=httpx.MockTransport(handler)),
        ):
            client = await self.passport._create_http_client()

        async def unsuccessful_callback(client: httpx.AsyncClient) -> bool:
            client.cookies.set("partial", "test", domain="auth.example.test")
            return False

        async with client:
            await client.get(login_url)
            await client.get("http://auth.example.test/private")
            await client.get("https://auth.example.test/private-not-in-scope")
            await client.get("https://outside.test/private")
            self.assertFalse(
                await self.passport._try_service_http(
                    "Fixture", unsuccessful_callback, client
                )
            )
            await client.get(login_url + "/redirect")

        self.assertEqual(str(requests[-1].url), child_url)
        self.assertEqual(
            [
                set(request.headers["cookie"].split("; "))
                if "cookie" in request.headers
                else set()
                for request in requests
            ],
            [
                {"host=test", "domain=test"},
                set(),
                set(),
                set(),
                {"host=test", "domain=test", "issued=test"},
                {"domain=test"},
            ],
        )

    async def test_http_callbacks_use_passport_cookie_and_keep_service_sessions(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "id.ustc.edu.cn":
                self.assertEqual(request.headers["cookie"], "CASTGC=test")
                if request.url.params["service"] == "jw":
                    return httpx.Response(
                        302,
                        headers={
                            "location": "https://jw.ustc.edu.cn/ucas-sso/callback"
                        },
                    )
            if request.url.host != "jw.ustc.edu.cn":
                return catalog_callback(request)
            self.assertNotIn("CASTGC", request.headers.get("cookie", ""))
            match request.url.path:
                case "/ucas-sso/login":
                    return httpx.Response(
                        302,
                        headers={"location": "https://id.ustc.edu.cn/login?service=jw"},
                    )
                case "/ucas-sso/callback":
                    return httpx.Response(
                        302,
                        headers={
                            "location": "/",
                            "set-cookie": "JW_SESSION=test; Path=/",
                        },
                    )
                case "/":
                    return httpx.Response(200)
                case "/for-std/course-select":
                    self.assertEqual(request.headers["cookie"], "JW_SESSION=test")
                    return httpx.Response(
                        302, headers={"location": "/for-std/course-select/123"}
                    )
                case "/for-std/course-select/123":
                    return httpx.Response(200)
                case _:
                    raise AssertionError(f"Unexpected JW path {request.url.path}")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            client.cookies.set("CASTGC", "test", domain="id.ustc.edu.cn")
            await self.passport._after_login(
                RequestSession(client=client, page=self.page)
            )
            self.assertEqual(
                client.cookies.get("ustc_cas_auth", domain="catalog.ustc.edu.cn"),
                "test",
            )
            self.assertEqual(
                client.cookies.get("JW_SESSION", domain="jw.ustc.edu.cn"), "test"
            )
        self.page.goto.assert_not_awaited()
        self.page.context.cookies.assert_not_awaited()

    async def test_catalog_uses_browser_without_a_valid_http_session(self) -> None:
        def insecure_redirect(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), CATALOG_SSO_URL)
            return httpx.Response(
                302, headers={"location": "http://id.ustc.edu.cn/login"}
            )

        def without_session_cookie(request: httpx.Request) -> httpx.Response:
            response = catalog_callback(request)
            if request.url.path == "/ustc_cas_login":
                del response.headers["set-cookie"]
            return response

        def clears_session_cookie(request: httpx.Request) -> httpx.Response:
            response = catalog_callback(request)
            if request.url.host == "catalog.ustc.edu.cn" and request.url.path == "/":
                response.headers["set-cookie"] = "ustc_cas_auth=; Path=/; Max-Age=0"
            return response

        self.passport.jw_login = False
        for handler in (
            insecure_redirect,
            without_session_cookie,
            clears_session_cookie,
        ):
            with (
                self.subTest(scenario=handler.__name__),
                patch.object(self.passport, "_finish_login") as finish,
            ):
                self.page.reset_mock()
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler), follow_redirects=True
                ) as client:
                    await self.passport._after_login(
                        RequestSession(client=client, page=self.page)
                    )
                self.page.goto.assert_awaited_once_with(
                    CATALOG_SSO_URL, wait_until="domcontentloaded"
                )
                finish.assert_awaited_once()
                self.page.context.cookies.assert_awaited_once()

    async def test_jw_transport_failure_preserves_catalog_session(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "jw.ustc.edu.cn":
                if request.url.path == "/ucas-sso/login":
                    return httpx.Response(
                        302,
                        headers={
                            "location": "/continue",
                            "set-cookie": "PARTIAL_SESSION=test; Path=/",
                        },
                    )
                self.assertEqual(request.headers["cookie"], "PARTIAL_SESSION=test")
                raise httpx.ConnectError("unavailable")
            return catalog_callback(request)

        self.page.context.cookies.return_value = [
            {
                "name": "JW_SESSION",
                "value": "browser",
                "domain": "jw.ustc.edu.cn",
                "path": "/",
            }
        ]
        with patch.object(self.passport, "_login_jw") as browser_jw:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                await self.passport._after_login(
                    RequestSession(client=client, page=self.page)
                )
                self.assertEqual(
                    client.cookies.get("ustc_cas_auth", domain="catalog.ustc.edu.cn"),
                    "test",
                )
                self.assertEqual(
                    client.cookies.get("JW_SESSION", domain="jw.ustc.edu.cn"), "browser"
                )
                self.assertNotIn("PARTIAL_SESSION", client.cookies)
        browser_jw.assert_awaited_once()
        self.page.goto.assert_not_awaited()
