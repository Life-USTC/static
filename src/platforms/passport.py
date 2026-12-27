"""HTTP sessions authenticated by the shared Go portal-token flow."""

import asyncio
import logging
import os
import re
from contextlib import AsyncExitStack
from http.cookiejar import Cookie, DefaultCookiePolicy
from time import monotonic

import httpx
from dotenv import load_dotenv

from src.http import RequestSession
from src.platforms.portal_login import login as portal_login
from src.school_core import decide, resource_url


def school_timeout_ms() -> int:
    timeout = int(os.getenv("USTC_TIMEOUT_MS", "60000"))
    if timeout <= 0:
        raise ValueError("USTC_TIMEOUT_MS must be positive")
    return timeout


def _create_request_http_client(
    *, cookies: httpx.Cookies, user_agent: str
) -> httpx.AsyncClient:
    cookies.jar.set_policy(
        DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain)
    )

    async def apply_cookie_scope(request: httpx.Request) -> None:
        if "portal_cookie_header" in request.extensions:
            # The Go protocol owns auth cookies, including local invalidation
            # of Gate's old identity session. Do not restore it from this jar.
            request.headers.pop("cookie", None)
            if cookie := request.extensions["portal_cookie_header"]:
                request.headers["cookie"] = cookie
            return
        # HTTPX copies cookies into a default-policy jar when building requests.
        request.headers.pop("cookie", None)
        cookies.set_cookie_header(request)

    return httpx.AsyncClient(
        cookies=cookies.jar,
        follow_redirects=True,
        timeout=school_timeout_ms() / 1000,
        trust_env=False,
        limits=httpx.Limits(max_connections=3, max_keepalive_connections=3),
        event_hooks={"request": [apply_cookie_scope]},
        headers={
            "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
            "user-agent": user_agent,
        },
    )


def _token_cas_url(url: httpx.URL) -> httpx.URL:
    if url.host == "passport.ustc.edu.cn" and url.path == "/login":
        return url.copy_with(host="id.ustc.edu.cn", path="/cas/login")
    return url


async def _service_redirects(
    client: httpx.AsyncClient, url: str, service_host: str
) -> list[httpx.Response]:
    url = str(_token_cas_url(httpx.URL(url)))
    responses = [await client.get(url, follow_redirects=False)]
    for _ in range(client.max_redirects):
        request = responses[-1].next_request
        if request is None:
            break
        if not await decide(
            "passport.redirect",
            {"service": service_host, "target": _callback_url(request.url)},
        ):
            break
        target = _token_cas_url(request.url)
        if target != request.url:
            headers = {
                k: v
                for k, v in request.headers.items()
                if k not in {"cookie", "host", "referer"}
            }
            request = client.build_request(request.method, target, headers=headers)
        responses.append(await client.send(request, follow_redirects=False))
    return responses


def _callback_url(url: httpx.URL) -> str:
    return str(url.copy_with(query=None, fragment=None))


def _is_catalog_auth_cookie(cookie: Cookie, controls: dict[str, str]) -> bool:
    return (
        cookie.name == controls["catalog_cookie"]
        and cookie.domain.removeprefix(".") in controls["catalog_domains"].split(",")
        and cookie.path == "/"
        and bool(cookie.value)
        and not cookie.is_expired()
    )


async def _catalog_service_http(client: httpx.AsyncClient) -> bool:
    controls = await decide("passport.browser")
    host = controls["catalog_host"]
    responses = await _service_redirects(
        client, await resource_url("catalog.sso"), host
    )
    final = responses[-1]
    issued_session = any(
        response.url.host == host
        and response.url.path == controls["catalog_callback"]
        and response.is_redirect
        and any(
            _is_catalog_auth_cookie(cookie, controls) for cookie in response.cookies.jar
        )
        for response in responses[:-1]
    )
    retained_session = any(
        _is_catalog_auth_cookie(cookie, controls) for cookie in client.cookies.jar
    )
    authenticated = await decide(
        "passport.catalog_callback",
        {
            "status": final.status_code,
            "url": _callback_url(final.url),
            "issued": issued_session,
            "retained": retained_session,
        },
    )
    if not authenticated:
        logging.getLogger(__name__).info(
            "Catalog callback received %s after %d redirects "
            "(service=%s, issued=%s, retained=%s)",
            final.status_code,
            len(responses) - 1,
            final.url.host == host,
            issued_session,
            retained_session,
        )
    return authenticated


def jw_inline_user_id(url: str, html: str) -> str | None:
    """New JW pages initialize the selection widget without an ID redirect."""
    if url != "https://jw.ustc.edu.cn/for-std/course-select":
        return None
    matches = re.findall(
        r"""\.getOpenTurn\(\s*\{\s*bizTypeId:\s*[0-9]+,\s*studentId:\s*([0-9]+),"""
        r"""\s*url:\s*\{\s*fetchOpenTurns:\s*["']/ws/for-std/course-select/open-turns["']""",
        html,
    )
    return matches[0] if len(matches) == 1 else None


async def _jw_service_http(client: httpx.AsyncClient) -> bool:
    host = (await decide("passport.browser"))["jw_host"]

    async def check(operation: str) -> str:
        responses = await _service_redirects(
            client, await resource_url(operation), host
        )
        response = responses[-1]
        result = await decide(
            "passport.jw_callback",
            {"status": response.status_code, "url": _callback_url(response.url)},
        )
        if (
            operation == "jw.course_select"
            and result == "course_select"
            and jw_inline_user_id(_callback_url(response.url), response.text)
        ):
            return "complete"
        if result != "complete":
            logging.getLogger(__name__).info(
                "JW callback %s received %s after %d redirects (service=%s, result=%s)",
                operation,
                response.status_code,
                len(responses) - 1,
                response.url.host == host,
                result,
            )
        return result

    result = await check("jw.sso")
    if result == "course_select":
        result = await check("jw.course_select")
    return result == "complete"


class USTCSession:
    def __init__(self, *, after_login_services=True, catalog_login=True, jw_login=True):
        load_dotenv()
        self.after_login_services = after_login_services
        self.catalog_login = catalog_login
        self.jw_login = jw_login
        self.timeout_ms = school_timeout_ms()
        if self.timeout_ms > 180000:
            raise ValueError(
                "USTC_TIMEOUT_MS must not exceed 180000 for authentication"
            )
        self.token = os.getenv("USTC_PORTAL_TOKEN", "")
        self.identity = os.getenv("USTC_IDENTITY", "")
        if not self.token.strip():
            raise ValueError("USTC_PORTAL_TOKEN must be set")
        if self.identity not in ("undergraduate", "graduate"):
            raise ValueError("USTC_IDENTITY must be undergraduate or graduate")
        self.logger = logging.getLogger(__name__)
        self.resources = AsyncExitStack()

    async def __aenter__(self) -> RequestSession:
        try:
            client = await self.resources.enter_async_context(
                _create_request_http_client(
                    cookies=httpx.Cookies(), user_agent="Life-USTC/portal-http uni-app"
                )
            )
            await portal_login(client, self.token, self.identity, self.timeout_ms)
            session = RequestSession(
                client=client, page=None, timeout_ms=self.timeout_ms
            )
            if self.after_login_services:
                await self._after_login(session)
            return session
        except BaseException:
            await self.resources.aclose()
            raise

    async def __aexit__(self, *_):
        await self.resources.aclose()

    async def _try_service_http(self, label, authenticate, client) -> bool:
        started = monotonic()
        try:
            async with asyncio.timeout(self.timeout_ms / 1000):
                if await authenticate(client):
                    self.logger.info(
                        "%s sign-in completed over HTTP in %.1fs",
                        label,
                        monotonic() - started,
                    )
                    return True
        except (httpx.InvalidURL, httpx.RequestError, TimeoutError) as error:
            self.logger.info(
                "%s sign-in failed over HTTP in %.1fs (%s)",
                label,
                monotonic() - started,
                type(error).__name__,
            )
        return False

    async def _after_login(self, session: RequestSession) -> None:
        for enabled, label, authenticate in (
            (self.catalog_login, "Catalog", _catalog_service_http),
            (self.jw_login, "JW", _jw_service_http),
        ):
            if enabled and not await self._try_service_http(
                label, authenticate, session.client
            ):
                raise RuntimeError(f"{label} rejected the portal identity")
