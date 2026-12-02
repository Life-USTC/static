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
from http.cookiejar import Cookie, DefaultCookiePolicy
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
from src.school_core import decide, resource_url

_SERVICE_HTTP_TIMEOUT_SECONDS = 10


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
    cookies.jar.set_policy(
        DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain)
    )

    async def apply_cookie_scope(request: httpx.Request) -> None:
        # HTTPX copies cookies into a default-policy jar when building requests.
        request.headers.pop("cookie", None)
        cookies.set_cookie_header(request)

    return httpx.AsyncClient(
        cookies=cookies.jar,
        follow_redirects=True,
        trust_env=False,
        limits=httpx.Limits(max_connections=3, max_keepalive_connections=3),
        event_hooks={"request": [apply_cookie_scope]},
        headers={
            "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
            "user-agent": user_agent,
        },
    )


async def _service_redirects(
    client: httpx.AsyncClient, url: str, service_host: str
) -> list[httpx.Response]:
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


async def _jw_service_http(client: httpx.AsyncClient) -> bool:
    host = (await decide("passport.browser"))["jw_host"]

    async def check(operation: str) -> str:
        response = (
            await _service_redirects(client, await resource_url(operation), host)
        )[-1]
        return await decide(
            "passport.jw_callback",
            {"status": response.status_code, "url": _callback_url(response.url)},
        )

    result = await check("jw.sso")
    if result == "course_select":
        result = await check("jw.course_select")
    return result == "complete"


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

    async def _wait_for_login_rejection(self) -> str | None:
        handle = await self.page.wait_for_function(
            """() => {
                if (location.origin !== "https://id.ustc.edu.cn" &&
                    location.origin !== "https://passport.ustc.edu.cn") return false;

                const visible = element => {
                    const bounds = element?.getBoundingClientRect();
                    if (!bounds?.width || !bounds.height ||
                        getComputedStyle(element).visibility !== "visible") {
                        return false;
                    }
                    for (let node = element; node; node = node.parentElement) {
                        if (getComputedStyle(node).opacity === "0") return false;
                    }
                    return true;
                };

                const errors = document.querySelectorAll("#login-error-msg");
                const rejected = [...errors].some(
                    error => visible(error) && error.innerText?.trim()
                );
                if (rejected) return "rejected";
                const captchas = document.querySelectorAll(
                    'input[name="captcha_code"]'
                );
                return [...captchas].some(visible) ? "captcha" : false;
            }"""
        )
        try:
            result = await handle.json_value()
        finally:
            await handle.dispose()
        if result == "captcha":
            return "School login requires a CAPTCHA"
        if result == "rejected":
            return "School login was rejected"
        return None

    async def _wait_for_login_step(
        self,
        target: re.Pattern[str],
        forms: dict[_LoginStep, Locator],
        *,
        watch_failure: bool = False,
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
        rejection = (
            asyncio.create_task(self._wait_for_login_rejection())
            if watch_failure
            else None
        )
        waiters = [*tasks.values(), *([rejection] if rejection is not None else [])]
        try:
            done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            message = None
            if rejection is not None and rejection in done:
                if not rejection.cancelled() and rejection.exception() is None:
                    message = rejection.result()
                if message is None and len(done) == 1:
                    await asyncio.wait(
                        tasks.values(), return_when=asyncio.FIRST_COMPLETED
                    )
            ready = next(
                (
                    step
                    for step, task in tasks.items()
                    if task.done() and not task.cancelled() and task.exception() is None
                ),
                None,
            )
            if ready is _LoginStep.COMPLETE or target.search(self.page.url):
                await tasks[_LoginStep.COMPLETE]
                return _LoginStep.COMPLETE
            if message is not None:
                raise ValueError(message)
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
            # Preserve the browser error when a required wait times out or fails.
            next(task for task in tasks.values() if task.done()).result()
            raise AssertionError("No sign-in step became ready")
        finally:
            for task in waiters:
                task.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)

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
            submitted = False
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
                    step = await self._wait_for_login_step(
                        success, selected, watch_failure=submitted
                    )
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
                    submitted = True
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
                        submitted = True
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
        entry = (await decide("passport.browser"))["entry"]

        async def attempt():
            async with self._authentication_time("Passport") as deadline:
                await self.context.clear_cookies()
                navigation_started = monotonic()
                await self.page.goto(entry, wait_until="domcontentloaded")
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
        client.cookies.clear()
        client.cookies.update(previous_cookies)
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
                controls = await decide("passport.browser")
                await self.page.goto(
                    await resource_url("catalog.sso"), wait_until="domcontentloaded"
                )
                await self._finish_login(controls["catalog_success"], deadline)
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
        controls = await decide("passport.browser")
        course_select = await resource_url("jw.course_select")
        user_url = re.compile(controls["jw_user"])
        await self.page.goto(course_select, wait_until="domcontentloaded")
        if user_url.match(self.page.url):
            return
        if controls["jw_login_path"] in self.page.url:
            await self.page.get_by_role("link", name=controls["jw_login_label"]).click()
        else:
            await self.page.goto(
                await resource_url("jw.sso"), wait_until="domcontentloaded"
            )
        await self._finish_login(controls["jw_success"], deadline)
        if user_url.match(self.page.url):
            return
        await self.page.goto(course_select, wait_until="domcontentloaded")
        await self.page.wait_for_url(user_url, wait_until="domcontentloaded")

    async def _create_http_client(self) -> httpx.AsyncClient:
        cookies = httpx.Cookies()
        _add_browser_cookies_to_jar(cookies, await self.context.cookies())
        return _create_request_http_client(
            cookies=cookies, user_agent=await self.page.evaluate("navigator.userAgent")
        )
