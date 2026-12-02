import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from src.platforms.passport import USTCSession, _create_request_http_client
from src.platforms.portal_login import allowed_navigation, login


class PortalLoginTest(unittest.IsolatedAsyncioTestCase):
    async def test_helper_cookie_invalidation_overrides_httpx_mirror(self):
        requests = []
        factory = httpx.AsyncClient
        with patch(
            "src.platforms.passport.httpx.AsyncClient",
            side_effect=lambda **kwargs: factory(
                transport=httpx.MockTransport(
                    lambda request: requests.append(request) or httpx.Response(200)
                ),
                **kwargs,
            ),
        ):
            client = _create_request_http_client(
                cookies=httpx.Cookies(), user_agent="fixture"
            )
        async with client:
            client.cookies.set(
                "SESSION", "previous-identity", domain="id.ustc.edu.cn", path="/gate/"
            )
            for cookie in ("", "SESSION=new-identity"):
                await client.get(
                    "https://id.ustc.edu.cn/gate/getUser",
                    headers={"Cookie": cookie},
                    extensions={"portal_cookie_header": cookie},
                )
            await client.get("https://id.ustc.edu.cn/gate/getUser")
        self.assertNotIn("cookie", requests[0].headers)
        self.assertEqual(requests[1].headers["cookie"], "SESSION=new-identity")
        self.assertEqual(requests[2].headers["cookie"], "SESSION=previous-identity")

    async def test_real_helper_uses_http_and_preserves_cookie_scope(self):
        calls = []

        def handle(request):
            calls.append(request)
            self.assertEqual(request.extensions["timeout"]["read"], 7.0)
            if request.url.host == "i.ustc.edu.cn":
                self.assertEqual(request.url.params["token"], "synthetic")
                return httpx.Response(
                    302, headers={"location": "https://id.ustc.edu.cn/gate/cas-success"}
                )
            if request.url.path == "/gate/cas-success":
                return httpx.Response(
                    200,
                    headers={
                        "set-cookie": (
                            "SOURCEID_TGC=fixture; Secure; Path=/cas/; HttpOnly"
                        )
                    },
                )
            if request.url.path == "/gate/getUser":
                self.assertNotIn("cookie", request.headers)
                return httpx.Response(
                    200, json={"objectId": "graduate", "username": "SA123"}
                )
            self.assertEqual(request.url.path, "/cas/api/user/identity/find/graduate")
            self.assertEqual(request.headers["cookie"], "SOURCEID_TGC=fixture")
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "identities": [
                            {
                                "identityId": "graduate",
                                "identityCategoryCode": "03",
                                "value": "SA123",
                            }
                        ]
                    },
                },
            )

        factory = httpx.AsyncClient
        with patch(
            "src.platforms.passport.httpx.AsyncClient",
            side_effect=lambda **kwargs: factory(
                transport=httpx.MockTransport(handle), **kwargs
            ),
        ):
            client = _create_request_http_client(
                cookies=httpx.Cookies(), user_agent="fixture"
            )
        async with client:
            await login(client, "synthetic", "graduate", 7000)
            cookie = next(iter(client.cookies.jar))
            self.assertFalse(cookie.domain_specified)
            self.assertEqual(cookie.path, "/cas/")
        self.assertEqual(len(calls), 5)

    async def test_transport_timeout_is_distinct_from_token_rejection(self):
        def handle(request):
            raise httpx.ReadTimeout("private upstream URL", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with self.assertRaises(RuntimeError) as caught:
                await login(client, "private-token", "graduate", 7000)
        self.assertIn("bootstrap", str(caught.exception))
        self.assertIn("deadline exceeded", str(caught.exception))
        self.assertNotIn("private", str(caught.exception))
        self.assertNotIn("replace USTC_PORTAL_TOKEN", str(caught.exception))

    async def test_expired_token_and_external_redirect_fail(self):
        for external in (False, True):
            calls = []

            def handle(request, calls=calls, external=external):
                calls.append(request)
                if external:
                    return httpx.Response(
                        302, headers={"location": "https://outside.invalid/"}
                    )
                return httpx.Response(401)

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handle)
            ) as client:
                with self.assertRaises(RuntimeError) as caught:
                    await login(client, "private-token", "graduate", 5000)
            self.assertNotIn("private-token", str(caught.exception))
            self.assertEqual(len(calls), 1)

    async def test_cancellation_kills_helper_and_credentials_use_stdin(self):
        process = MagicMock()
        process.returncode = None
        process.stdin.drain = AsyncMock()
        process.stdout.readline = AsyncMock(side_effect=asyncio.CancelledError)
        process.wait = AsyncMock()
        with patch(
            "src.platforms.portal_login.asyncio.create_subprocess_exec",
            return_value=process,
        ) as create:
            async with httpx.AsyncClient() as client:
                with self.assertRaises(asyncio.CancelledError):
                    await login(client, "private-token", "graduate", 1000)
        process.kill.assert_called_once()
        self.assertNotIn("private-token", str(create.call_args.args))
        self.assertFalse(
            any(k.startswith("USTC_") for k in create.call_args.kwargs["env"])
        )
        self.assertEqual(
            json.loads(process.stdin.write.call_args.args[0])["token"], "private-token"
        )

    def test_config_requires_token_and_explicit_identity(self):
        for environment, message in [
            ({}, "USTC_PORTAL_TOKEN"),
            ({"USTC_PORTAL_TOKEN": "fixture"}, "USTC_IDENTITY"),
        ]:
            with (
                patch("src.platforms.passport.load_dotenv"),
                patch.dict(os.environ, environment, clear=True),
                self.assertRaisesRegex(ValueError, message),
            ):
                USTCSession()

    def test_allowlist(self):
        self.assertTrue(allowed_navigation("https://id.ustc.edu.cn/cas/login"))
        for url in [
            "http://id.ustc.edu.cn",
            "https://id.ustc.edu.cn.evil.test",
            "https://x@id.ustc.edu.cn",
        ]:
            self.assertFalse(allowed_navigation(url))
