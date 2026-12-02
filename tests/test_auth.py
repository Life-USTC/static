import json
import os
import unittest
from unittest.mock import patch

import httpx

from src.http import RequestSession
from src.platforms.passport import (
    USTCSession,
    _create_request_http_client,
)

CATALOG_SSO_URL = (
    "https://passport.ustc.edu.cn/login?"
    "service=https://catalog.ustc.edu.cn/ustc_cas_login?next=https://catalog.ustc.edu.cn/"
)
JW_COURSE_SELECT_URL = "https://jw.ustc.edu.cn/for-std/course-select"
JW_SSO_URL = "https://jw.ustc.edu.cn/ucas-sso/login"


class RequestSessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_http_session_smoke(self):
        attempts = {}

        async def handler(request):
            path = request.url.path
            attempts[path] = attempts.get(path, 0) + 1
            if path == "/retry" and attempts[path] < 3:
                return httpx.Response(503)
            if path == "/forbidden":
                return httpx.Response(403)
            if path == "/for-std/course-select":
                return httpx.Response(
                    302,
                    headers={
                        "location": path + "/" + request.headers["cookie"].split("=")[1]
                    },
                )
            if request.method == "POST":
                self.assertEqual(json.loads(request.content), {"lessonIds": ["1"]})
                self.assertIn("application/json", request.headers["content-type"])
            self.assertIn("SESSION=", request.headers["cookie"])
            return httpx.Response(200, json={"ok": True})

        from src.platforms.jw import _get_jw_user_id

        async with (
            httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
                cookies={"SESSION": "101"},
                follow_redirects=True,
            ) as first,
            httpx.AsyncClient(
                transport=httpx.MockTransport(handler),
                cookies={"SESSION": "202"},
                follow_redirects=True,
            ) as second,
        ):
            session = RequestSession(client=first, page=None)
            with patch("src.http.retry_delay", return_value=0):
                self.assertEqual(
                    await session.get_json("https://example.test/retry"), {"ok": True}
                )
                await session.post_json(
                    "https://example.test/post", data={"lessonIds": ["1"]}
                )
                with self.assertRaises(httpx.HTTPStatusError):
                    await session.get_json("https://example.test/forbidden")
            self.assertEqual(await _get_jw_user_id(session), "101")
            self.assertEqual(
                await _get_jw_user_id(RequestSession(client=second, page=None)), "202"
            )
            self.assertEqual(await _get_jw_user_id(session), "101")
        self.assertEqual(attempts["/retry"], 3)
        self.assertEqual(attempts["/forbidden"], 1)
        self.assertEqual(attempts["/for-std/course-select"], 2)

    async def test_authenticated_client_ignores_proxy(self):
        with patch.dict(os.environ, {"ALL_PROXY": "socks5://127.0.0.1:1"}):
            async with _create_request_http_client(
                cookies=httpx.Cookies(), user_agent="test"
            ) as client:
                self.assertIsInstance(client, httpx.AsyncClient)


class USTCSessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_http_login_and_cleanup(self):
        for fails in (False, True):
            with (
                self.subTest(fails=fails),
                patch("src.platforms.passport.load_dotenv"),
                patch.dict(
                    os.environ,
                    {"USTC_PORTAL_TOKEN": "fixture", "USTC_IDENTITY": "graduate"},
                ),
            ):
                client = httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda r: httpx.Response(200))
                )
                with (
                    patch(
                        "src.platforms.passport._create_request_http_client",
                        return_value=client,
                    ),
                    patch(
                        "src.platforms.passport.portal_login",
                        side_effect=RuntimeError("expired") if fails else None,
                    ) as login,
                ):
                    session = USTCSession(after_login_services=False)
                    if fails:
                        with self.assertRaisesRegex(RuntimeError, "expired"):
                            await session.__aenter__()
                    else:
                        async with session as result:
                            self.assertIsNone(result.page)
                            self.assertIs(result.client, client)
                        login.assert_awaited_once_with(
                            client, "fixture", "graduate", 60000
                        )
                self.assertTrue(client.is_closed)
