"""Browser adapter for the Go USTC Passport login flow."""

import asyncio
import json
import logging
import os
import re
import signal
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from enum import StrEnum
from http.cookiejar import Cookie
from time import monotonic

import httpx
from dotenv import load_dotenv
from patchright.async_api import Error as BrowserError
from patchright.async_api import Locator, async_playwright
from patchright.async_api import TimeoutError as BrowserTimeoutError
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from src.http import RequestSession, _add_browser_cookies_to_jar

CATALOG_SSO_URL = (
    "https://passport.ustc.edu.cn/login?"
    "service=https://catalog.ustc.edu.cn/ustc_cas_login?next=https://catalog.ustc.edu.cn/"
)
JW_SSO_URL = "https://jw.ustc.edu.cn/ucas-sso/login"
JW_COURSE_SELECT_URL = "https://jw.ustc.edu.cn/for-std/course-select"
JW_USER_URL = re.compile(
    r"^https://jw\.ustc\.edu\.cn/for-std/course-select/(?:[^/?#]+/)*\d+(?:[/?#]|$)"
)
_SERVICE_HTTP_TIMEOUT_SECONDS = 10
_PASSPORT_HOSTS = {"id.ustc.edu.cn", "passport.ustc.edu.cn"}
_CATALOG_HOST = "catalog.ustc.edu.cn"
_CATALOG_AUTH_COOKIE = "ustc_cas_auth"
_JW_HOST = "jw.ustc.edu.cn"


class _LoginStep(StrEnum):
    COMPLETE = "complete"
    PASSWORD = "password"
    TOTP = "totp"
    PASSWORD_TAB = "password_tab"
    TOTP_TAB = "totp_tab"


def school_timeout_ms() -> int:
    timeout = int(os.getenv("USTC_TIMEOUT_MS", "60000"))
    if timeout <= 0:
        raise ValueError("USTC_TIMEOUT_MS must be positive")
    return timeout


def _create_request_http_client(
    *, cookies: httpx.Cookies, user_agent: str
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        cookies=cookies,
        follow_redirects=True,
        trust_env=False,
        limits=httpx.Limits(max_connections=3, max_keepalive_connections=3),
        headers={
            "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
            "user-agent": user_agent,
        },
    )


async def _service_redirects(
    client: httpx.AsyncClient, url: str, service_host: str
) -> list[httpx.Response]:
    allowed_hosts = _PASSPORT_HOSTS | {service_host}
    responses = [await client.get(url, follow_redirects=False)]
    for _ in range(client.max_redirects):
        request = responses[-1].next_request
        if request is None:
            break
        target = request.url
        if (
            target.scheme != "https"
            or target.host not in allowed_hosts
            or target.port is not None
            or target.userinfo
        ):
            break
        responses.append(await client.send(request, follow_redirects=False))
    return responses


def _is_catalog_auth_cookie(cookie: Cookie) -> bool:
    return (
        cookie.name == _CATALOG_AUTH_COOKIE
        and cookie.domain.removeprefix(".") in {_CATALOG_HOST, "ustc.edu.cn"}
        and cookie.path == "/"
        and bool(cookie.value)
        and not cookie.is_expired()
    )


async def _catalog_service_http(client: httpx.AsyncClient) -> bool:
    responses = await _service_redirects(client, CATALOG_SSO_URL, _CATALOG_HOST)
    final = responses[-1]
    issued_session = any(
        response.url.host == _CATALOG_HOST
        and response.url.path == "/ustc_cas_login"
        and response.is_redirect
        and any(_is_catalog_auth_cookie(cookie) for cookie in response.cookies.jar)
        for response in responses[:-1]
    )
    retained_session = any(
        _is_catalog_auth_cookie(cookie) for cookie in client.cookies.jar
    )
    authenticated = (
        final.status_code == 200
        and final.url.host == _CATALOG_HOST
        and final.url.path == "/"
        and issued_session
        and retained_session
    )
    if not authenticated:
        logging.getLogger(__name__).info(
            "Catalog callback received %s after %d redirects "
            "(service=%s, issued=%s, retained=%s)",
            final.status_code,
            len(responses) - 1,
            final.url.host == _CATALOG_HOST,
            issued_session,
            retained_session,
        )
    return authenticated


async def _jw_service_http(client: httpx.AsyncClient) -> bool:
    response = (await _service_redirects(client, JW_SSO_URL, _JW_HOST))[-1]
    if (
        response.status_code != 200
        or response.url.host != _JW_HOST
        or response.url.path.rstrip("/") in {"/login", "/ucas-sso/login"}
    ):
        return False
    if JW_USER_URL.match(str(response.url)):
        return True
    response = (await _service_redirects(client, JW_COURSE_SELECT_URL, _JW_HOST))[-1]
    return response.status_code == 200 and bool(JW_USER_URL.match(str(response.url)))


async def _install_chromium() -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "patchright",
        "install",
        "chromium",
        env={
            key: value
            for key, value in os.environ.items()
            if not key.startswith("USTC_PASSPORT_")
        },
        start_new_session=os.name == "posix",
    )
    try:
        status = await process.wait()
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            if os.name == "posix":
                # The Python CLI starts the Patchright driver as a child.
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        await process.wait()
        raise
    if status:
        raise RuntimeError(f"Chromium installation failed with exit status {status}")


class USTCSession:
    def __init__(
        self,
        headless: bool = True,
        *,
        after_login_services: bool = True,
        catalog_login: bool = True,
        jw_login: bool = True,
    ):
        load_dotenv()
        self.headless = headless
        self.after_login_services = after_login_services
        self.catalog_login = catalog_login
        self.jw_login = jw_login
        self.timeout_ms = school_timeout_ms()
        self.attempts = max(int(os.getenv("USTC_LOGIN_ATTEMPTS", "3")), 1)
        self.username = os.getenv("USTC_PASSPORT_USERNAME", "")
        self.password = os.getenv("USTC_PASSPORT_PASSWORD", "")
        if not self.username or not self.password:
            raise ValueError(
                "USTC_PASSPORT_USERNAME and USTC_PASSPORT_PASSWORD must be set"
            )
        self.totp = os.getenv("USTC_PASSPORT_TOTP_URL", "")
        self.logger = logging.getLogger(__name__)
        self.resources = AsyncExitStack()

    async def __aenter__(self) -> RequestSession:
        try:
            if os.getenv("USTC_INSTALL_CHROMIUM") == "1":
                await _install_chromium()
            self.playwright = await self.resources.enter_async_context(
                async_playwright()
            )
            self.browser = await self.playwright.chromium.launch(headless=self.headless)
            self.resources.push_async_callback(self.browser.close)
            self.context = await self.browser.new_context(locale="zh-CN")
            self.resources.push_async_callback(self.context.close)
            self.page = await self.context.new_page()
            self.resources.push_async_callback(self.page.close)
            self.page.set_default_timeout(self.timeout_ms)
            await self._login()
            client = await self.resources.enter_async_context(
                await self._create_http_client()
            )
            session = RequestSession(
                client=client, page=self.page, timeout_ms=self.timeout_ms
            )
            if self.after_login_services:
                await self._after_login(session)
            return session
        except BaseException:
            await self.resources.aclose()
            raise

    async def __aexit__(self, *_):
        await self.resources.aclose()

    async def _wait_for_login_step(
        self, target: re.Pattern[str], forms: dict[_LoginStep, Locator]
    ) -> _LoginStep:
        tasks = {
            _LoginStep.COMPLETE: asyncio.create_task(
                self.page.wait_for_url(target, wait_until="domcontentloaded")
            ),
            **{
                step: asyncio.create_task(form.wait_for(state="visible"))
                for step, form in forms.items()
            },
        }
        try:
            await asyncio.wait(tasks.values(), return_when=asyncio.FIRST_COMPLETED)
            ready = next(
                (
                    step
                    for step, task in tasks.items()
                    if task.done() and task.exception() is None
                ),
                None,
            )
            if ready in (_LoginStep.PASSWORD_TAB, _LoginStep.TOTP_TAB):
                for preferred, form in forms.items():
                    if preferred is ready:
                        break
                    if await form.is_visible():
                        ready = preferred
                        break
            if target.search(self.page.url):
                await tasks[_LoginStep.COMPLETE]
                return _LoginStep.COMPLETE
            if ready is not None:
                return ready
            # This path preserves the browser error if the page closed or timed out.
            next(task for task in tasks.values() if task.done()).result()
            raise AssertionError("No sign-in step became ready")
        finally:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)

    async def _finish_login(self, target: str, deadline: asyncio.Timeout) -> None:
        success = re.compile(target)
        helper = os.getenv("LIFE_USTC_PASSPORT_HELPER", "ustc-passport")
        try:
            process = await asyncio.create_subprocess_exec(
                helper,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env={
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith("USTC_PASSPORT_")
                },
            )
        except FileNotFoundError:
            raise RuntimeError("install the Client Core ustc-passport helper") from None

        stdin, stdout = process.stdin, process.stdout
        assert stdin is not None and stdout is not None

        async def reply(value: dict[str, str | int]) -> None:
            stdin.write(json.dumps(value).encode() + b"\n")
            await stdin.drain()

        callback_started = None
        try:
            await reply(
                {
                    "totp": self.totp,
                    "timeout_ms": self.timeout_ms,
                    "include_controls": True,
                }
            )
            line = await stdout.readline()
            if not line:
                raise RuntimeError(
                    "Client Core school sign-in helper returned no controls"
                )
            controls = json.loads(line)
            username = self.page.locator(controls["username"] + ":visible")
            password = self.page.locator(controls["password"] + ":visible")
            submit = self.page.locator(controls["password_submit"] + ":visible")
            code = self.page.locator(controls["otp_input"] + ":visible")
            otp_submit = self.page.locator(controls["otp_submit"] + ":visible")
            forms = {
                _LoginStep.PASSWORD: (
                    self.page.locator("body")
                    .filter(has=username)
                    .filter(has=password)
                    .filter(has=submit)
                ),
                _LoginStep.TOTP: code,
                _LoginStep.PASSWORD_TAB: self.page.get_by_role(
                    "tab", name=controls["password_tab"], exact=True
                ),
                _LoginStep.TOTP_TAB: (
                    self.page.locator("body")
                    .filter(has_not=username)
                    .filter(has_not=password)
                    .get_by_role("tab", name=controls["otp_tab"], exact=True)
                ),
            }
            while line := await stdout.readline():
                request = json.loads(line)
                operation = request["operation"]
                if operation == "done":
                    if error := request.get("error"):
                        raise ValueError(error)
                    if await process.wait():
                        break
                    if callback_started is not None:
                        self.logger.info(
                            "School authentication: OTP callback reached in %.1fs",
                            monotonic() - callback_started,
                        )
                    return
                if operation == "wait":
                    selected = {
                        _LoginStep(step): forms[step] for step in request["steps"]
                    }
                    step = await self._wait_for_login_step(success, selected)
                    await reply({"operation": "result", "step": step})
                    continue
                if operation != "act":
                    break
                step = _LoginStep(request["step"])
                if step is _LoginStep.PASSWORD:
                    self.logger.info("School authentication: credentials")
                    await username.fill(self.username)
                    await password.fill(self.password)
                    await submit.click(no_wait_after=True)
                elif step is _LoginStep.TOTP:
                    if "timeout_ms" in request:
                        expires = deadline.when()
                        verify_by = (
                            asyncio.get_running_loop().time()
                            + request["timeout_ms"] / 1000
                        )
                        if expires is not None and verify_by > expires:
                            deadline.reschedule(verify_by)
                    else:
                        await self._submit_totp(code, otp_submit, request["code"])
                        callback_started = monotonic()
                elif step in (_LoginStep.PASSWORD_TAB, _LoginStep.TOTP_TAB):
                    await forms[step].click()
                else:
                    break
                await reply({"operation": "result"})
            raise RuntimeError("Client Core school sign-in helper ended unexpectedly")
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            stdin.close()

    async def _submit_totp(self, code: Locator, submit: Locator, value: str) -> None:
        started = monotonic()
        await code.fill(value)
        self.logger.info(
            "School authentication: OTP input filled in %.1fs", monotonic() - started
        )
        await submit.click(no_wait_after=True)
        self.logger.info(
            "School authentication: OTP submit clicked in %.1fs", monotonic() - started
        )

    @asynccontextmanager
    async def _authentication_time(
        self, service: str
    ) -> AsyncGenerator[asyncio.Timeout]:
        self.logger.info("%s sign-in started", service)
        started = monotonic()
        try:
            async with asyncio.timeout(self.timeout_ms / 1000) as deadline:
                yield deadline
        except (TimeoutError, BrowserTimeoutError):
            raise TimeoutError(
                f"{service} sign-in timed out after {monotonic() - started:.1f}s"
            ) from None
        except BrowserError:
            raise RuntimeError(f"{service} sign-in failed in the browser") from None
        self.logger.info(
            "%s sign-in completed in %.1fs", service, monotonic() - started
        )

    async def _login(self):
        async def attempt():
            async with self._authentication_time("Passport") as deadline:
                await self.context.clear_cookies()
                navigation_started = monotonic()
                await self.page.goto(
                    "https://id.ustc.edu.cn", wait_until="domcontentloaded"
                )
                self.logger.info(
                    "Passport entry navigation completed in %.1fs",
                    monotonic() - navigation_started,
                )
                await self._finish_login("cas-success", deadline)

        await AsyncRetrying(
            stop=stop_after_attempt(self.attempts),
            retry=retry_if_exception_type(TimeoutError),
            wait=wait_exponential(multiplier=1, max=10),
            before_sleep=lambda state: self.logger.warning(
                "School login timeout; retry %s/%s", state.attempt_number, self.attempts
            ),
            reraise=True,
        )(attempt)

    async def _try_service_http(
        self,
        label: str,
        authenticate: Callable[[httpx.AsyncClient], Awaitable[bool]],
        client: httpx.AsyncClient,
    ) -> bool:
        started = monotonic()
        previous_cookies = httpx.Cookies(client.cookies)
        try:
            async with asyncio.timeout(
                min(self.timeout_ms / 1000, _SERVICE_HTTP_TIMEOUT_SECONDS)
            ):
                if await authenticate(client):
                    self.logger.info(
                        "%s sign-in completed over HTTP in %.1fs",
                        label,
                        monotonic() - started,
                    )
                    return True
        except (httpx.InvalidURL, httpx.RequestError, TimeoutError) as error:
            self.logger.info(
                "%s HTTP sign-in interrupted: %s", label, type(error).__name__
            )
        client.cookies = previous_cookies
        self.logger.info(
            "%s HTTP sign-in fell back to the browser after %.1fs",
            label,
            monotonic() - started,
        )
        return False

    async def _after_login(self, session: RequestSession | None = None) -> None:
        if self.catalog_login and (
            session is None
            or not await self._try_service_http(
                "Catalog", _catalog_service_http, session.client
            )
        ):
            async with self._authentication_time("Catalog") as deadline:
                await self.page.goto(CATALOG_SSO_URL, wait_until="domcontentloaded")
                await self._finish_login(
                    r"^https://catalog\.ustc\.edu\.cn/(?!ustc_cas_login)", deadline
                )
            if session is not None:
                await session.sync_cookies_from_page()
        if self.jw_login and (
            session is None
            or not await self._try_service_http("JW", _jw_service_http, session.client)
        ):
            async with self._authentication_time("JW") as deadline:
                await self._login_jw(deadline)
            if session is not None:
                await session.sync_cookies_from_page()

    async def _login_jw(self, deadline: asyncio.Timeout) -> None:
        await self.page.goto(JW_COURSE_SELECT_URL, wait_until="domcontentloaded")
        if JW_USER_URL.match(self.page.url):
            return
        if "jw.ustc.edu.cn/login" in self.page.url:
            await self.page.get_by_role("link", name="统一身份认证登录").click()
        else:
            await self.page.goto(JW_SSO_URL, wait_until="domcontentloaded")
        await self._finish_login(
            r"^https://jw\.ustc\.edu\.cn/(?!login(?:[/?#]|$)|ucas-sso/login)", deadline
        )
        if JW_USER_URL.match(self.page.url):
            return
        await self.page.goto(JW_COURSE_SELECT_URL, wait_until="domcontentloaded")
        await self.page.wait_for_url(JW_USER_URL, wait_until="domcontentloaded")

    async def _create_http_client(self) -> httpx.AsyncClient:
        cookies = httpx.Cookies()
        _add_browser_cookies_to_jar(cookies, await self.context.cookies())
        return _create_request_http_client(
            cookies=cookies, user_agent=await self.page.evaluate("navigator.userAgent")
        )
