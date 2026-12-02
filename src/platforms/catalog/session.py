"""Use public Catalog responses until the service requests authentication."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from src.http import DEFAULT_HTTP_TIMEOUT_MS, RequestSession

_CATALOG_HOST = "catalog.ustc.edu.cn"
_SSO_HOSTS = {"id.ustc.edu.cn", "passport.ustc.edu.cn"}
_READ_POSTS = {"/api/teach/course/infos", "/api/teach/lesson/infos"}


def _is_catalog(url: httpx.URL) -> bool:
    return url.scheme == "https" and url.host == _CATALOG_HOST and url.port is None


def _is_login(url: httpx.URL) -> bool:
    path = url.path.rstrip("/")
    if _is_catalog(url):
        return path == "/ustc_cas_login"
    return (
        url.scheme == "https"
        and url.port is None
        and url.host in _SSO_HOSTS
        and path in {"", "/login", "/cas/login"}
    )


def _needs_login(response: httpx.Response) -> bool:
    redirect = response.next_request
    return (
        response.status_code in {401, 403}
        or _is_login(response.url)
        or (redirect is not None and _is_login(redirect.url))
    )


async def _request_catalog(
    client: httpx.AsyncClient, method: str, url: str, **params: Any
) -> httpx.Response:
    response = await client.request(method, url, follow_redirects=False, **params)
    redirects = 0
    while request := response.next_request:
        # Let the caller handle SSO, and keep application cookies on Catalog.
        if not _is_catalog(request.url) or _is_login(request.url):
            break
        if redirects >= client.max_redirects:
            raise httpx.TooManyRedirects(
                "Exceeded maximum number of Catalog redirects", request=request
            )
        response = await client.send(request, follow_redirects=False)
        redirects += 1
    return response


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
        if not _is_catalog(resource):
            raise ValueError("Catalog requests must target the Catalog HTTPS origin")
        if self._authenticated is not None:
            return await _request_catalog(self._authenticated, method, url, **params)

        response = await _request_catalog(self.client, method, url, **params)
        authenticate = self._authenticate
        if (
            authenticate is not None
            and _needs_login(response)
            and (
                method == "GET"
                or (
                    method == "POST"
                    and resource.path in _READ_POSTS
                    and "json" in params
                )
            )
        ):
            client = await self._authenticated_client(authenticate)
            return await _request_catalog(client, method, url, **params)
        return response
