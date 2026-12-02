import unittest
from functools import partial
from unittest.mock import AsyncMock, patch

import httpx
from tenacity import AsyncRetrying

from src.http import RequestSession, retry_after_seconds


class RetryAfterTest(unittest.IsolatedAsyncioTestCase):
    def test_numeric_retry_after_is_bounded_and_finite(self) -> None:
        for value, expected in (
            ("2.5", 2.5),
            ("100", 30.0),
            ("-4", 0.0),
            ("NaN", 0.0),
            ("Inf", 0.0),
            ("-Inf", 0.0),
        ):
            with self.subTest(value=value):
                self.assertEqual(retry_after_seconds(value), expected)

    async def test_request_retries_with_backoff_when_retry_after_is_nan(self) -> None:
        requests = 0

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal requests
            requests += 1
            if requests == 1:
                return httpx.Response(429, headers={"Retry-After": "NaN"})
            return httpx.Response(200, json={"ready": True})

        sleep = AsyncMock()
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            session = RequestSession(client=client, page=None, transient_retries=1)
            with patch("src.http.AsyncRetrying", partial(AsyncRetrying, sleep=sleep)):
                result = await session.get_json("https://example.test/resources")

        self.assertEqual(result, {"ready": True})
        self.assertEqual(requests, 2)
        sleep.assert_awaited_once_with(1.0)
