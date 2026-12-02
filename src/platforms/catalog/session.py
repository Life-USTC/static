"""Use public Catalog responses until the service requests authentication."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from src.http import DEFAULT_HTTP_TIMEOUT_MS, RequestSession
from src.school_core import decide


def _without_query(url: httpx.URL) -> str:
    return str(url.copy_with(query=None, fragment=None))


async def _request_catalog(
    client: httpx.AsyncClient,
    method: str,
    resource: httpx.URL,
    *,
    can_authenticate: bool,
    **params: Any,
) -> tuple[httpx.Response, bool]:
    response = await client.request(method, resource, follow_redirects=False, **params)
    redirects = 0
    while True:
        request = response.next_request
        if request is None and not can_authenticate:
            return response, False
        policy = await decide(
            "catalog.response",
            {
                "resource": _without_query(resource),
                "url": _without_query(response.url),
                "redirect": _without_query(request.url) if request else "",
                "method": method,
                "status": response.status_code,
                "hasJson": "json" in params,
            },
        )
        # Let the caller handle SSO, and keep application cookies on Catalog.
        if request is None or not policy["followRedirect"]:
            return response, can_authenticate and policy["authenticate"]
        if redirects >= client.max_redirects:
            raise httpx.TooManyRedirects(
                "Exceeded maximum number of Catalog redirects", request=request
            )
        response = await client.send(request, follow_redirects=False)
        redirects += 1


class CatalogSession(RequestSession):
    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        authenticate: Callable[[], Awaitable[RequestSession]] | None = None,
        timeout_ms: int = DEFAULT_HTTP_TIMEOUT_MS,
    ):
        super().__init__(client=client, page=None, timeout_ms=timeout_ms)
        self._authenticate = authenticate
        self._authentication_lock = asyncio.Lock()
        self._authenticated: httpx.AsyncClient | None = None
        self._authentication_error: Exception | None = None
        self._checked_origin: str | None = None

    async def _authenticated_client(
        self, authenticate: Callable[[], Awaitable[RequestSession]]
    ) -> httpx.AsyncClient:
        async with self._authentication_lock:
            if self._authenticated is not None:
                return self._authenticated
            if self._authentication_error is not None:
                raise RuntimeError("Catalog authentication failed") from (
                    self._authentication_error
                )
            self.logger.info("Catalog requires school authentication")
            try:
                self._authenticated = (await authenticate()).client
            except Exception as error:
                self._authentication_error = error
                raise RuntimeError("Catalog authentication failed") from error
            return self._authenticated

    async def _send(self, method: str, url: str, **params: Any) -> httpx.Response:
        resource = httpx.URL(url)
        origin = _without_query(resource.copy_with(path="/"))
        if origin != self._checked_origin:
            if not await decide("catalog.origin", {"url": origin}):
                raise ValueError(
                    "Catalog requests must target the Catalog HTTPS origin"
                )
            self._checked_origin = origin
        if self._authenticated is not None:
            response, _ = await _request_catalog(
                self._authenticated, method, resource, can_authenticate=False, **params
            )
            return response

        authenticate = self._authenticate
        response, needs_authentication = await _request_catalog(
            self.client,
            method,
            resource,
            can_authenticate=authenticate is not None,
            **params,
        )
        if authenticate is not None and needs_authentication:
            client = await self._authenticated_client(authenticate)
            response, _ = await _request_catalog(
                client, method, resource, can_authenticate=False, **params
            )
        return response
