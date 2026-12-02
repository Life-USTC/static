"""Adapt Client Core school operations to Static's HTTP and browser sessions."""

import asyncio
import json
import os
import subprocess
from contextlib import suppress
from typing import Any


def _command() -> tuple[str, str]:
    return os.getenv("LIFE_USTC_PASSPORT_HELPER", "ustc-passport"), "collector"


def _environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"PATH", "SYSTEMROOT"}
    }


def _input(operation: str, args: dict[str, Any] | None, *, decision: bool) -> bytes:
    return json.dumps(
        {"operation": operation, "arguments": args, "decision": decision}
    ).encode()


def _output(operation: str, code: int | None, output: bytes) -> Any:
    if code:
        raise RuntimeError(f"Client Core collector helper failed for {operation}")
    result = json.loads(output)
    if isinstance(result, dict) and (error := result.get("error")):
        if result.get("error_kind") == "type":
            raise TypeError(error)
        if result.get("error_kind") == "service":
            raise RuntimeError(error)
        raise ValueError(error)
    return result


async def _call(operation: str, args: dict[str, Any] | None, *, decision: bool) -> Any:
    payload = _input(operation, args, decision=decision)
    try:
        process = await asyncio.create_subprocess_exec(
            *_command(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=_environment(),
        )
    except FileNotFoundError:
        raise RuntimeError(
            "install the pinned Client Core ustc-passport helper"
        ) from None
    exchange = asyncio.create_task(process.communicate(payload))
    try:
        output, _ = await asyncio.shield(exchange)
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            process.kill()
        await exchange
        raise
    return _output(operation, process.returncode, output)


async def describe(operation: str, args: dict[str, Any] | None = None) -> dict:
    return await _call(operation, args, decision=False)


async def decide(operation: str, args: dict[str, Any] | None = None) -> Any:
    return await _call(operation, args, decision=True)


async def resource_url(operation: str, args: dict[str, Any] | None = None) -> str:
    return (await describe(operation, args))["url"]


def _call_sync(operation: str, args: dict[str, Any] | None, *, decision: bool) -> Any:
    try:
        process = subprocess.run(
            _command(),
            input=_input(operation, args, decision=decision),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_environment(),
            check=False,
        )
    except FileNotFoundError:
        raise RuntimeError(
            "install the pinned Client Core ustc-passport helper"
        ) from None
    return _output(operation, process.returncode, process.stdout)


def decide_sync(operation: str, args: dict[str, Any] | None = None) -> Any:
    return _call_sync(operation, args, decision=True)


def source_url(operation: str, args: dict[str, Any] | None = None) -> str:
    return _call_sync(operation, args, decision=False)["url"]


async def request(
    session, operation: str, args: dict[str, Any] | None = None, **options
):
    spec = await describe(operation, args)
    if headers := spec.get("headers"):
        options["headers"] = headers | options.get("headers", {})
    if spec["method"] == "POST":
        return await session.post(
            spec["url"], spec.get("json"), json_body=True, **options
        )
    return await session.get(spec["url"], **options)


async def request_json(
    session,
    operation: str,
    args: dict[str, Any] | None = None,
    *,
    include_url=False,
    **options,
):
    spec = await describe(operation, args)
    if headers := spec.get("headers"):
        options["headers"] = headers | options.get("headers", {})
    url = spec["url"]
    if spec["method"] == "POST":
        payload = await session.post_json(url, data=spec.get("json"), **options)
    else:
        payload = await session.get_json(url, **options)
    return (url, payload) if include_url else payload
