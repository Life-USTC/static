from unittest import IsolatedAsyncioTestCase

import httpx

from src.platforms.young_archive import LIFE_USTC_YOUNG_URL, _published_series_ids


class PublishedYoungSeriesIndexTest(IsolatedAsyncioTestCase):
    def _client(self, *, duplicate: bool = False, mixed_generations: bool = False):
        def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual(
                str(request.url.copy_with(query=None)), LIFE_USTC_YOUNG_URL
            )
            self.assertEqual(request.url.params["category"], "系列项目")
            self.assertNotIn("x-access-token", request.headers)
            page = int(request.url.params["page"])
            return httpx.Response(
                200,
                json={
                    "pagination": {
                        "page": page,
                        "pageSize": 100,
                        "total": 101,
                        "totalPages": 2,
                    },
                    "meta": {
                        "source": {
                            "lastSyncedAt": "different"
                            if page == 2 and mixed_generations
                            else "same"
                        }
                    },
                    "data": [
                        {"youngId": str(i), "categoryCode": "1"}
                        for i in (
                            range(100) if page == 1 else [99 if duplicate else 100]
                        )
                    ],
                },
            )

        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    async def test_complete_id_index(self):
        async with self._client() as client:
            self.assertEqual(
                await _published_series_ids(client), {str(i) for i in range(101)}
            )

    async def test_disagreement_or_duplicate_discards_the_index(self):
        async with self._client(mixed_generations=True) as client:
            with self.assertRaisesRegex(ValueError, "changed during pagination"):
                await _published_series_ids(client)
        async with self._client(duplicate=True) as client:
            with self.assertRaisesRegex(
                ValueError, "Invalid published Young series ID"
            ):
                await _published_series_ids(client)
