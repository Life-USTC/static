"""Execute Client Core's HTTP-only portal protocol over private local pipes."""

import asyncio
import base64
import json
import logging
import os
from contextlib import suppress
from contextvars import ContextVar
from urllib.parse import urlsplit

import httpx

_AUTH_HOSTS = {
    "i.ustc.edu.cn",
    "portal.ustc.edu.cn",
    "id.ustc.edu.cn",
    "passport.ustc.edu.cn",
}
_MAX_RESPONSE = 4 << 20


_AUTHENTICATING = ContextVar("portal_authenticating", default=False)


class _AuthLogFilter(logging.Filter):
    def filter(self, record):
        return not _AUTHENTICATING.get()


# HTTPX logs full request URLs at INFO; HTTP Core may log response headers.
# Silence only the current authentication task, including its redirect hops.
for _name in (
    "httpx",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.connection",
    "httpcore.proxy",
    "httpcore.socks",
    "httpcore.connection_pool",
):
    logging.getLogger(_name).addFilter(_AuthLogFilter())


def allowed_navigation(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme == "https" and parsed.netloc in _AUTH_HOSTS


async def login(
    client: httpx.AsyncClient, token: str, identity: str, timeout_ms: int
) -> None:
    helper = os.getenv("LIFE_USTC_PASSPORT_HELPER", "ustc-passport")
    process = None
    log_context = _AUTHENTICATING.set(True)
    try:
        async with asyncio.timeout(timeout_ms / 1000):
            process = await asyncio.create_subprocess_exec(
                helper,
                "portal",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=8 << 20,
                env={
                    k: v
                    for k, v in os.environ.items()
                    if k.upper() in {"PATH", "SYSTEMROOT"}
                },
            )
            assert process.stdin is not None and process.stdout is not None
            stdin = process.stdin

            async def reply(value):
                stdin.write(json.dumps(value).encode() + b"\n")
                await stdin.drain()

            await reply(
                {"token": token, "identity": identity, "timeout_ms": timeout_ms}
            )
            while line := await process.stdout.readline():
                action = json.loads(line)
                if action["operation"] == "done":
                    if action.get("error"):
                        raise RuntimeError(action["error"])
                    if await process.wait():
                        raise RuntimeError("Portal authentication helper failed")
                    return
                if action["operation"] != "request" or not allowed_navigation(
                    action.get("url", "")
                ):
                    raise RuntimeError("Portal authentication target rejected")
                try:
                    headers = [
                        (k, v)
                        for k, values in action["headers"].items()
                        for v in values
                    ]
                    cookie = next((v for k, v in headers if k.lower() == "cookie"), "")
                    if not cookie:
                        headers.append(("Cookie", ""))
                    async with client.stream(
                        action["method"],
                        action["url"],
                        headers=headers,
                        content=base64.b64decode(action.get("body") or ""),
                        follow_redirects=False,
                        # The surrounding deadline bounds the whole protocol;
                        # HTTPX's default five-second hop timeout is too short
                        # for CAS callbacks when several collectors sign in.
                        timeout=timeout_ms / 1000,
                        extensions={"portal_cookie_header": cookie},
                    ) as response:
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > _MAX_RESPONSE:
                                raise ValueError("Authentication response too large")
                        result = {
                            "status": response.status_code,
                            "headers": {
                                k: response.headers.get_list(k)
                                for k in response.headers
                            },
                            "body": base64.b64encode(body).decode(),
                        }
                    await reply(result)
                except httpx.TimeoutException:
                    await reply({"error": True, "error_kind": "timeout"})
                except Exception:
                    await reply({"error": True})
            raise RuntimeError("Portal authentication helper ended unexpectedly")
    except FileNotFoundError:
        raise RuntimeError("Install the pinned Client Core helper") from None
    except TimeoutError:
        raise RuntimeError("Portal authentication timed out") from None
    finally:
        _AUTHENTICATING.reset(log_context)
        if process is not None:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            if process.stdin is not None:
                process.stdin.close()
