import asyncio
import json
import os
import re
import signal
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, call, patch

import httpx
from patchright.async_api import BrowserContext, JSHandle, Locator, Page
from patchright.async_api import Error as BrowserError

from src.http import RequestSession
from src.platforms.passport import (
    USTCSession,
    _create_request_http_client,
    _install_chromium,
    _LoginStep,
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
    def create_session(
        self, totp_uri: str = "", *, jw_login: bool = True
    ) -> USTCSession:
        with patch.dict(
            os.environ,
            {
                "USTC_PASSPORT_USERNAME": "user",
                "USTC_PASSPORT_PASSWORD": "password",
                "USTC_PASSPORT_TOTP_URL": totp_uri,
            },
        ):
            return USTCSession(after_login_services=False, jw_login=jw_login)

    def test_accepts_a_short_school_totp_secret(self) -> None:
        uri = "otpauth://totp/test?secret=JBSWY3DPEHPK3PXP&period=30"
        self.assertEqual(self.create_session(uri).totp, uri)

    async def test_chromium_install_requires_opt_in(self) -> None:
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                session = self.create_session()
                settings = {"USTC_INSTALL_CHROMIUM": "1"} if enabled else {}
                with (
                    patch.dict(os.environ, settings, clear=True),
                    patch("src.platforms.passport._install_chromium") as install,
                    patch(
                        "src.platforms.passport.async_playwright",
                        side_effect=RuntimeError("start browser"),
                    ),
                    self.assertRaisesRegex(RuntimeError, "start browser"),
                ):
                    await session.__aenter__()
                self.assertEqual(install.await_count, int(enabled))

    async def test_chromium_install_failure_stops_before_browser_start(self) -> None:
        session = self.create_session()
        process = MagicMock(spec=asyncio.subprocess.Process)
        process.wait.return_value = 7
        with (
            patch.dict(
                os.environ,
                {
                    "PLAYWRIGHT_BROWSERS_PATH": "browser-cache",
                    "USTC_INSTALL_CHROMIUM": "1",
                    "USTC_PASSPORT_PASSWORD": "private",
                },
                clear=True,
            ),
            patch(
                "src.platforms.passport.asyncio.create_subprocess_exec",
                return_value=process,
            ) as create,
            patch("src.platforms.passport.async_playwright") as playwright,
            self.assertRaisesRegex(RuntimeError, "Chromium installation failed.*7"),
        ):
            await session.__aenter__()

        invocation = create.await_args
        assert invocation is not None
        self.assertEqual(
            invocation.args,
            (sys.executable, "-m", "patchright", "install", "chromium"),
        )
        env = invocation.kwargs["env"]
        self.assertEqual(env["PLAYWRIGHT_BROWSERS_PATH"], "browser-cache")
        self.assertNotIn("USTC_PASSPORT_PASSWORD", env)
        playwright.assert_not_called()

    async def test_chromium_install_cancellation_reaps_process(self) -> None:
        process = MagicMock(spec=asyncio.subprocess.Process, pid=1234)
        process.wait.side_effect = [asyncio.CancelledError(), -9]
        with (
            patch(
                "src.platforms.passport.asyncio.create_subprocess_exec",
                return_value=process,
            ),
            patch("src.platforms.passport.os.killpg", create=True) as kill_group,
            self.assertRaises(asyncio.CancelledError),
        ):
            await _install_chromium()

        self.assertEqual(process.wait.await_count, 2)
        if os.name == "posix":
            kill_group.assert_called_once_with(process.pid, signal.SIGKILL)
        else:
            process.kill.assert_called_once_with()

    async def test_success_url_takes_precedence_over_visible_forms(self) -> None:
        session = self.create_session()
        session.page = page = MagicMock(spec=Page, url="https://id.ustc.edu.cn/done")
        form = MagicMock(spec=Locator)
        handle = MagicMock(spec=JSHandle)
        handle.json_value.return_value = "rejected"
        page.wait_for_function.return_value = handle
        self.assertEqual(
            await session._wait_for_login_step(
                re.compile("/done$"), {_LoginStep.PASSWORD: form}, watch_failure=True
            ),
            _LoginStep.COMPLETE,
        )
        page.wait_for_url.assert_awaited_once()
        handle.dispose.assert_awaited_once()

    async def test_tab_wait_cannot_preempt_a_visible_higher_priority_step(self) -> None:
        async def pending(*_args, **_kwargs):
            await asyncio.Event().wait()

        session = self.create_session()
        session.page = page = MagicMock(spec=Page, url="https://example.test/login")
        page.wait_for_url.side_effect = pending
        for preferred, fallback in (
            (_LoginStep.PASSWORD, _LoginStep.PASSWORD_TAB),
            (_LoginStep.TOTP, _LoginStep.PASSWORD_TAB),
            (_LoginStep.PASSWORD_TAB, _LoginStep.TOTP_TAB),
        ):
            with self.subTest(preferred=preferred, fallback=fallback):
                visible = MagicMock(spec=Locator)
                visible.wait_for.side_effect = pending
                visible.is_visible.return_value = True
                tab = MagicMock(spec=Locator)
                self.assertEqual(
                    await session._wait_for_login_step(
                        re.compile("/done$"), {preferred: visible, fallback: tab}
                    ),
                    preferred,
                )

    async def test_password_then_visible_totp_invokes_browser_actions(self) -> None:
        session = self.create_session("123456")
        session.page = page = MagicMock(spec=Page)
        locators = {}
        page.locator.side_effect = lambda selector: locators.setdefault(
            selector, MagicMock(spec=Locator)
        )
        page.get_by_role.return_value = MagicMock(spec=Locator)
        with (
            patch.object(
                session,
                "_wait_for_login_step",
                side_effect=[_LoginStep.PASSWORD, _LoginStep.TOTP, _LoginStep.COMPLETE],
            ) as wait,
            self.assertLogs(session.logger) as logs,
        ):
            async with asyncio.timeout(60) as deadline:
                await session._finish_login("/done", deadline)

        locators["#nameInput:visible"].fill.assert_awaited_once_with("user")
        locators["button#submitBtn:visible"].click.assert_awaited_once()
        locators["input.opt_code_input:visible"].fill.assert_awaited_once_with("123456")
        locators['button[type="submit"]:visible'].click.assert_awaited_once()
        page.get_by_role.return_value.click.assert_not_awaited()
        self.assertEqual(
            [invocation.kwargs["watch_failure"] for invocation in wait.await_args_list],
            [False, True, True],
        )
        log_messages = "\n".join(logs.output)
        self.assertIn("OTP input filled", log_messages)
        self.assertIn("OTP submit clicked", log_messages)
        self.assertIn("OTP callback reached", log_messages)
        self.assertNotIn("123456", log_messages)

    async def test_submitted_login_reports_rejection_without_retrying(self) -> None:
        async def pending(*_args, **_kwargs):
            await asyncio.Event().wait()

        async def verify(result: str, message: str) -> None:
            session = self.create_session()
            session.attempts = 3
            session.context = MagicMock(spec=BrowserContext)
            session.page = page = MagicMock(
                spec=Page, url="https://passport.ustc.edu.cn/cas/login"
            )
            page.wait_for_url.side_effect = pending
            handle = MagicMock(spec=JSHandle)
            handle.json_value.return_value = result
            page.wait_for_function.return_value = handle

            async def finish(target, _deadline):
                await session._wait_for_login_step(
                    re.compile(target), {}, watch_failure=True
                )

            with (
                patch.object(session, "_finish_login", side_effect=finish),
                self.assertRaisesRegex(ValueError, f"^{message}$"),
            ):
                await session._login()
            page.goto.assert_awaited_once()
            handle.dispose.assert_awaited_once()

        for result, message in (
            ("rejected", "School login was rejected"),
            ("captcha", "School login requires a CAPTCHA"),
        ):
            with self.subTest(result=result):
                await verify(result, message)

    async def test_optional_watcher_failure_preserves_pending_sign_in(self) -> None:
        async def verify(outcome: _LoginStep) -> None:
            session = self.create_session()
            session.page = page = MagicMock(
                spec=Page, url="https://id.ustc.edu.cn/cas/login"
            )
            body_failed = asyncio.Event()
            ready = asyncio.Event()
            handle = MagicMock(spec=JSHandle)

            async def unreadable():
                body_failed.set()
                raise BrowserError("private error from the browser")

            async def wait_for_step(*_args, **_kwargs):
                await ready.wait()

            async def wait_for_url(*_args, **_kwargs):
                await ready.wait()
                page.url = "https://id.ustc.edu.cn/cas-success"

            async def pending_url(*_args, **_kwargs):
                await asyncio.Event().wait()

            page.wait_for_url.side_effect = (
                wait_for_url if outcome is _LoginStep.COMPLETE else pending_url
            )
            form = MagicMock(spec=Locator)
            form.wait_for.side_effect = wait_for_step
            handle.json_value.side_effect = unreadable
            page.wait_for_function.return_value = handle
            forms: dict[_LoginStep, Locator] = (
                {_LoginStep.TOTP: form} if outcome is _LoginStep.TOTP else {}
            )
            async with asyncio.timeout(2):
                wait = asyncio.create_task(
                    session._wait_for_login_step(
                        re.compile("/cas-success$"), forms, watch_failure=True
                    )
                )
                await body_failed.wait()
                done, _ = await asyncio.wait([wait], timeout=0.01)
                self.assertFalse(done)
                ready.set()
                self.assertEqual(await wait, outcome)
            handle.dispose.assert_awaited_once()

        for outcome in (_LoginStep.TOTP, _LoginStep.COMPLETE):
            with self.subTest(outcome=outcome):
                await verify(outcome)

    async def test_otp_preserves_a_bounded_verification_window(self) -> None:
        session = self.create_session("123456")
        session.page = MagicMock(spec=Page)
        loop = asyncio.get_running_loop()
        for timeout_ms, remaining, minimum in (
            (60_000, 16, 30),
            (60_000, 45, None),
            (20_000, 2, 20),
        ):
            with self.subTest(timeout_ms=timeout_ms, remaining=remaining):
                session.timeout_ms = timeout_ms
                deadline = MagicMock(spec=asyncio.Timeout)
                entered = loop.time()
                deadline.when.return_value = entered + remaining
                with (
                    patch.object(
                        session,
                        "_wait_for_login_step",
                        side_effect=[_LoginStep.TOTP, _LoginStep.COMPLETE],
                    ) as wait,
                    patch.object(session, "_submit_totp") as submit,
                ):
                    await session._finish_login("/done", deadline)
                submit.assert_awaited_once()
                self.assertEqual(
                    [
                        invocation.kwargs["watch_failure"]
                        for invocation in wait.await_args_list
                    ],
                    [False, True],
                )
                if minimum is None:
                    deadline.reschedule.assert_not_called()
                else:
                    deadline.reschedule.assert_called_once()
                    verify_by = deadline.reschedule.call_args.args[0]
                    self.assertGreaterEqual(verify_by, entered + minimum)
                    self.assertLessEqual(verify_by, loop.time() + minimum)

    async def test_browser_error_does_not_report_input_values(self) -> None:
        session = self.create_session()
        session.page = MagicMock(spec=Page)
        session.context = MagicMock(spec=BrowserContext)
        with (
            patch.object(
                session, "_finish_login", side_effect=BrowserError("private input")
            ),
            self.assertRaisesRegex(
                RuntimeError, "^Passport sign-in failed in the browser$"
            ),
        ):
            await session._login()

    async def test_login_deadline_includes_navigation(self) -> None:
        async def slow_navigation(*_args, **_kwargs):
            await asyncio.Event().wait()

        session = self.create_session()
        session.timeout_ms = 10
        session.attempts = 1
        session.page = page = MagicMock(spec=Page)
        page.goto.side_effect = slow_navigation
        session.context = MagicMock(spec=BrowserContext)
        with (
            patch.object(session, "_finish_login") as finish,
            self.assertRaisesRegex(TimeoutError, "Passport sign-in timed out"),
        ):
            await session._login()
        finish.assert_not_called()

    async def test_catalog_login_can_skip_jw(self) -> None:
        session = self.create_session(jw_login=False)
        session.page = page = MagicMock(spec=Page)
        with patch.object(session, "_finish_login") as finish:
            await session._after_login()

        page.goto.assert_awaited_once_with(
            CATALOG_SSO_URL, wait_until="domcontentloaded"
        )
        finish.assert_awaited_once()

    async def test_jw_redirect_to_student_page_needs_no_second_navigation(self) -> None:
        session = self.create_session()
        session.page = page = MagicMock(spec=Page, url=JW_COURSE_SELECT_URL)

        async def finish(_target, _deadline):
            page.url = f"{JW_COURSE_SELECT_URL}/101"

        with patch.object(session, "_finish_login", side_effect=finish):
            async with asyncio.timeout(60) as deadline:
                await session._login_jw(deadline)
        self.assertEqual(
            page.goto.await_args_list,
            [
                call(JW_COURSE_SELECT_URL, wait_until="domcontentloaded"),
                call(JW_SSO_URL, wait_until="domcontentloaded"),
            ],
        )

    async def test_launch_failure_stops_playwright(self) -> None:
        playwright = _FakePlaywright(launch_error=RuntimeError("launch failed"))
        session = self.create_session()

        with (
            patch(
                "src.platforms.passport.async_playwright",
                return_value=_FakeManager(playwright),
            ),
            self.assertRaisesRegex(RuntimeError, "launch failed"),
        ):
            await session.__aenter__()

        playwright.stop.assert_awaited_once()

    async def test_login_failure_closes_all_browser_resources(self) -> None:
        playwright = _FakePlaywright()
        session = self.create_session()

        with (
            patch(
                "src.platforms.passport.async_playwright",
                return_value=_FakeManager(playwright),
            ),
            patch.object(
                session, "_login", AsyncMock(side_effect=RuntimeError("login failed"))
            ),
            self.assertRaisesRegex(RuntimeError, "login failed"),
        ):
            await session.__aenter__()

        playwright.page.close.assert_awaited_once()
        playwright.context.close.assert_awaited_once()
        playwright.browser.close.assert_awaited_once()
        playwright.stop.assert_awaited_once()


class _FakeManager:
    def __init__(self, playwright) -> None:
        self.playwright = playwright

    async def __aenter__(self):
        return self.playwright

    async def __aexit__(self, *_):
        await self.playwright.stop()


class _FakeChromium:
    def __init__(self, browser, launch_error=None) -> None:
        self.browser = browser
        self.launch_error = launch_error

    async def launch(self, *, headless):
        if self.launch_error:
            raise self.launch_error
        return self.browser


class _FakePlaywright:
    def __init__(self, launch_error=None) -> None:
        self.page = type(
            "Page",
            (),
            {"close": AsyncMock(), "set_default_timeout": lambda self, _: None},
        )()
        self.context = type(
            "Context",
            (),
            {"new_page": AsyncMock(return_value=self.page), "close": AsyncMock()},
        )()
        self.browser = type(
            "Browser",
            (),
            {"new_context": AsyncMock(return_value=self.context), "close": AsyncMock()},
        )()
        self.chromium = _FakeChromium(self.browser, launch_error)
        self.stop = AsyncMock()


if __name__ == "__main__":
    unittest.main()
