import os
import unittest
from functools import partial
from unittest.mock import patch

import httpx

from src.http import RequestSession
from src.platforms.jw import _get_jw_user_id
from src.platforms.passport import (
    USTCSession,
    _create_request_http_client,
    _service_redirects,
)
from tests.test_auth import CATALOG_SSO_URL


def catalog_callback(request: httpx.Request) -> httpx.Response:
    match request.url.host, request.url.path:
        case "passport.ustc.edu.cn", "/login":
            return httpx.Response(
                302,
                headers={"location": "https://id.ustc.edu.cn/login?service=catalog"},
            )
        case "id.ustc.edu.cn", "/login" | "/cas/login":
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
                    "USTC_PORTAL_TOKEN": "user",
                    "USTC_IDENTITY": "graduate",
                },
                clear=True,
            ),
        ):
            self.passport = USTCSession()

    async def test_host_cookie_is_not_forwarded_to_child(self):
        seen = []

        def handler(request):
            seen.append(request)
            if request.url.host == "id.ustc.edu.cn":
                return httpx.Response(
                    200,
                    headers={"set-cookie": "SOURCEID_TGC=fixture; Path=/cas/; Secure"},
                )
            return httpx.Response(200)

        with patch(
            "src.platforms.passport.httpx.AsyncClient",
            partial(httpx.AsyncClient, transport=httpx.MockTransport(handler)),
        ):
            client = _create_request_http_client(
                cookies=httpx.Cookies(), user_agent="fixture"
            )
        async with client:
            await client.get("https://id.ustc.edu.cn/cas/login")
            await client.get("https://child.id.ustc.edu.cn/cas/login")
        self.assertNotIn("cookie", seen[-1].headers)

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
            await self.passport._after_login(RequestSession(client=client, page=None))
            self.assertEqual(
                client.cookies.get("ustc_cas_auth", domain="catalog.ustc.edu.cn"),
                "test",
            )
            self.assertEqual(
                client.cookies.get("JW_SESSION", domain="jw.ustc.edu.cn"), "test"
            )

    async def test_jw_inline_selection_widget_requires_unique_identity(self):
        widget = (
            '<script>$(".open-turns").getOpenTurn({ bizTypeId: 2, studentId: 123, '
            'url: {fetchOpenTurns: "/ws/for-std/course-select/open-turns"} });</script>'
        )
        self.passport.catalog_login = False
        for html in (widget, widget * 2, "studentId: 123,", ""):

            def handler(request, html=html):
                if request.url.path == "/ucas-sso/login":
                    return httpx.Response(302, headers={"location": "/home"})
                return httpx.Response(200, text=html)

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)
            ) as client:
                session = RequestSession(client=client, page=None)
                if html == widget:
                    await self.passport._after_login(session)
                    self.assertEqual(await _get_jw_user_id(session), "123")
                else:
                    with self.assertRaisesRegex(RuntimeError, "JW rejected"):
                        await self.passport._after_login(session)
                    with self.assertRaisesRegex(ValueError, "not authenticated"):
                        await _get_jw_user_id(session)

    async def test_catalog_fails_without_a_valid_http_session(self) -> None:
        def insecure_redirect(request: httpx.Request) -> httpx.Response:
            self.assertEqual(
                str(request.url),
                CATALOG_SSO_URL.replace(
                    "passport.ustc.edu.cn/login", "id.ustc.edu.cn/cas/login"
                ),
            )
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
            with self.subTest(scenario=handler.__name__):
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler), follow_redirects=True
                ) as client:
                    with self.assertRaisesRegex(RuntimeError, "Catalog rejected"):
                        await self.passport._after_login(
                            RequestSession(client=client, page=None)
                        )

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

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaisesRegex(RuntimeError, "JW rejected"):
                await self.passport._after_login(
                    RequestSession(client=client, page=None)
                )
            self.assertEqual(
                client.cookies.get("ustc_cas_auth", domain="catalog.ustc.edu.cn"),
                "test",
            )

    async def test_redirect_to_legacy_alias_uses_id_cookie(self):
        seen = []

        def handler(request):
            seen.append(str(request.url))
            if request.url.host == "jw.ustc.edu.cn":
                return httpx.Response(
                    302,
                    headers={
                        "location": "https://passport.ustc.edu.cn/login?service=jw"
                    },
                )
            self.assertEqual(request.url.host, "id.ustc.edu.cn")
            self.assertEqual(request.url.path, "/cas/login")
            self.assertEqual(request.headers["cookie"], "SOURCEID_TGC=fixture")
            return httpx.Response(200)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            client.cookies.set(
                "SOURCEID_TGC", "fixture", domain="id.ustc.edu.cn", path="/cas/"
            )
            await _service_redirects(
                client, "https://jw.ustc.edu.cn/ucas-sso/login", "jw.ustc.edu.cn"
            )
        self.assertEqual(len(seen), 2)
