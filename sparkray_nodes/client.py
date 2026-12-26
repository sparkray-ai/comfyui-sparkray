"""A small asynchronous SparkRay client built on aiohttp, which ComfyUI already ships.

It covers only what the nodes need: the model catalogue, quotes, task creation and polling on the
unified ``/v1/tasks`` endpoints, uploads, downloads and chat completions. The Python SDK is not a
dependency: a custom node that installs nothing is one that cannot break somebody's environment.

The API speaks two dialects and both are parsed into one error type:

* ``/v1/*`` answers bare JSON, and errors as ``{"error": {"message", "type", "code"}}``;
* ``/api/v1/*`` wraps everything in ``{"code", "msg", "data", "request_id"}``.
"""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import json
import math
import mimetypes
import os
import random
import re
import tempfile
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp

from . import VERSION

USER_AGENT = f"SparkRay-ComfyUI/{VERSION}"
REQUEST_TIMEOUT_SECONDS = 30.0
UPLOAD_TIMEOUT_SECONDS = 600.0
DOWNLOAD_TIMEOUT_SECONDS = 900.0
CHAT_TIMEOUT_SECONDS = 600.0
MAX_JSON_BYTES = 32 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024
DOWNLOAD_CHUNK_BYTES = 256 * 1024

# Shared aiohttp session pool bounds (one keep-alive session per running event loop).
SHARED_CONNECTOR_LIMIT = 32
SHARED_CONNECTOR_LIMIT_PER_HOST = 16
SHARED_DNS_TTL_SECONDS = 300
SHARED_KEEPALIVE_TIMEOUT_SECONDS = 60.0

# Retry policy: bounded, exponential backoff with jitter, Retry-After honoured with positive jitter.
RETRYABLE_HTTP = frozenset({429, 500, 502, 503, 504})
MAX_RETRIES = 2
BACKOFF_BASE_SECONDS = 0.5
BACKOFF_CAP_SECONDS = 8.0
# A Retry-After longer than this is surfaced as an error instead of slept through on non-wait calls.
MAX_RETRY_AFTER_SECONDS = 60.0
# Hard ceiling on parsed Retry-After values to prevent float/int overflow on malformed headers.
MAX_PARSED_RETRY_AFTER_SECONDS = 86_400.0

# Polling: start snappy (<= 5 s for the first 15 s), progressively back off up to 20 s with jitter.
POLL_START_SECONDS = 2.0
POLL_FAST_WINDOW_SECONDS = 15.0
POLL_FAST_CAP_SECONDS = 5.0
POLL_MID_WINDOW_SECONDS = 60.0
POLL_MID_CAP_SECONDS = 12.0
POLL_MAX_SECONDS = 20.0
POLL_FACTOR = 1.5
POLL_ERROR_CAP_SECONDS = 30.0
POLL_HINT_MAX_SECONDS = 120.0
WAIT_GRACE_SECONDS = 60.0
DEFAULT_DEADLINE_SECONDS = 20 * 60

TERMINAL_STATES = frozenset({"succeeded", "failed", "canceled", "expired"})
ACTIVE_STATES = frozenset({"queued", "running"})
# With a non-terminal state: the submission is being verified. The task exists; keep polling.
REVIEW_PENDING = "review_pending"

CONSOLE_KEYS = "https://sparkray.ai/console/keys"
CONSOLE_BILLING = "https://sparkray.ai/console/billing"
CONSOLE_LOGS = "https://sparkray.ai/console/logs"
KEY_HOW_TO = (
    "Paste a key in Settings > SparkRay > API key, or set the SPARKRAY_API_KEY environment variable "
    "and restart ComfyUI."
)

# What to do about a business code. Codes from the job surface come as numbers; the same cases on
# the /v1 surface are recognised from their HTTP status and stable English message (see _detail_code).
RECOVERY_BY_CODE: Mapping[int, str] = {
    40004: (
        "This model does not support that combination of options. Change the option named in the "
        "message, or pick another model."
    ),
    40201: f"Your SparkRay balance is too low for this run. Top up at {CONSOLE_BILLING}, then run the node again.",
    40202: (
        "A spend cap on this API key or workspace has been reached. Raise the cap at "
        f"{CONSOLE_KEYS}, or wait for a daily or monthly cap to reset."
    ),
    40301: (
        f"This API key is not allowed to use this model. Allow the model on the key at {CONSOLE_KEYS}, or use "
        "another key."
    ),
    40302: f"This API key does not accept requests from this machine's IP address. Check the key at {CONSOLE_KEYS}.",
    40901: "The price went up after the quote. Nothing was created; run the node again to see the new price.",
    42901: "Too many tasks are running on this account. Wait for one to finish, then run the node again.",
}

InterruptCheck = Callable[[], None]


def _detail_code(status: int, code: Any, message: str) -> int | None:
    """The job-surface business code, also for /v1 errors that only carry a status and message."""
    if isinstance(code, int) and not isinstance(code, bool) and code > 999:
        return code
    text = message.lower()
    if status == 402:
        if "insufficient balance" in text:
            return 40201
        if "spend cap" in text or code == "spend_cap_exceeded":
            return 40202
    if status == 403 and "model not allowed" in text:
        return 40301
    if status == 409 and "review the updated price" in text:
        return 40901
    if status == 429 and "too many active tasks" in text:
        return 42901
    return None


IDEMPOTENCY_CONFLICT = "use a new idempotency key"


class SparkRayApiError(RuntimeError):
    """An HTTP, envelope or network failure, with the fields support asks for.

    ``status`` is the HTTP status (0 when SparkRay could not be reached), ``code`` the business code
    (a number on ``/api/v1``, a string such as ``invalid_api_key`` on ``/v1``), ``type`` the ``/v1``
    error type, ``reason`` the machine reason of an ``/api/v1`` error, ``request_id`` the request ID.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        code: int | str | None = None,
        type: str = "",
        reason: str = "",
        request_id: str = "",
        retry_after: float | None = None,
        permission: str = "",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.type = type
        self.reason = reason
        self.request_id = request_id
        self.retry_after = retry_after
        self.permission = permission

    @property
    def detail_code(self) -> int | None:
        return _detail_code(self.status, self.code, self.message)

    @property
    def too_many_active_tasks(self) -> bool:
        return self.detail_code == 42901

    @property
    def transient(self) -> bool:
        """A network failure, rate limit or server error that may clear on its own."""
        if self.too_many_active_tasks:
            return False
        return self.status == 0 or self.status in RETRYABLE_HTTP

    @property
    def recovery(self) -> str:
        """One sentence telling the user what to do."""
        known = RECOVERY_BY_CODE.get(self.detail_code or 0)
        if known:
            return known
        text = self.message.lower()
        if self.status == 0:
            return "Check the internet connection, and HTTPS_PROXY if this machine needs a proxy."
        if self.status == 401:
            return f"SparkRay did not accept the API key. Copy a valid key from {CONSOLE_KEYS}. {KEY_HOW_TO}"
        if self.status == 402:
            return f"Check your balance and the key's spend caps at {CONSOLE_BILLING}."
        if self.status == 403:
            needed = f" (it needs the {self.permission} permission)" if self.permission else ""
            return f"This API key lacks the permission for this request{needed}. Edit the key at {CONSOLE_KEYS}."
        if self.status == 409 and IDEMPOTENCY_CONFLICT in text:
            return "Change an input on the node (or its seed) so the run is sent as a new request."
        if self.status == 410:
            return "The output files of this task are no longer available."
        if self.status == 429:
            return "SparkRay is limiting the request rate for this account. Wait a moment, then run the node again."
        if self.status == 503 and "model is temporarily unavailable" in text:
            return "This model is temporarily unavailable. Try again shortly, or pick another model."
        if self.status >= 500:
            return "SparkRay had a temporary problem. Try again in a moment."
        return ""

    def __str__(self) -> str:
        parts = [self.message.rstrip(".") + "."]
        if self.recovery:
            parts.append(self.recovery)
        if self.request_id:
            parts.append(f"(request ID {self.request_id})")
        return " ".join(parts)


class PriceChangedError(SparkRayApiError):
    """409: the reservation would be higher than ``expectedCost``. Nothing was created."""


class SparkRayWaitTimeout(SparkRayApiError):
    """The wait ran out. The task keeps running on SparkRay and is billed normally."""

    def __init__(self, task_id: str, waited_seconds: float) -> None:
        super().__init__(
            f"Task {task_id} has not finished after {int(waited_seconds)} seconds of waiting. It keeps "
            "running on SparkRay and is billed normally; it was not submitted again",
        )
        self.task_id = task_id

    @property
    def transient(self) -> bool:
        return False

    @property
    def recovery(self) -> str:
        return (
            f"Get the result with the SparkRay Task Result node and task ID {self.task_id}, or queue the run "
            "again unchanged to keep waiting for the same task."
        )


class SparkRayTaskFailed(RuntimeError):
    """The task reached ``failed``, ``expired`` or ``canceled``."""

    def __init__(self, task: Mapping[str, Any]) -> None:
        self.task = dict(task)
        self.task_id = str(task.get("taskId") or task.get("id") or "")
        self.state = str(task.get("state") or "")
        self.error_code = str(task.get("errorCode") or "")
        self.error_message = str(task.get("errorMessage") or "")
        self.settled = task.get("settled") is True
        self.cost = task.get("cost")
        code = self.error_code or self.state
        message = self.error_message or f"the task ended as {self.state}"
        if self.error_code == "submission_rejected":
            billing = " It was rejected before running and its reservation was released."
        elif self.settled and self.cost not in (None, ""):
            from .pricing import format_usd

            billing = f" Final charge: {format_usd(self.cost)}."
        else:
            billing = ""
        super().__init__(f"{code}: {message}.{billing} (task {self.task_id})")


def _parse_retry_after(value: str | None, *, now: float | None = None) -> float | None:
    """Parse Retry-After as either delta-seconds or an RFC 9110 HTTP-date, clamped safely."""
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        seconds = float(text)
        if not math.isfinite(seconds):
            return MAX_PARSED_RETRY_AFTER_SECONDS
        return min(max(0.0, seconds), MAX_PARSED_RETRY_AFTER_SECONDS)
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    current = time.time() if now is None else now
    return min(max(0.0, parsed.timestamp() - current), MAX_PARSED_RETRY_AFTER_SECONDS)


def _retry_after_delay(retry_after: float) -> float:
    """Apply positive jitter (+0..20%) to Retry-After so clients never retry early or in lockstep."""
    clamped = (
        min(max(0.0, retry_after), MAX_PARSED_RETRY_AFTER_SECONDS)
        if math.isfinite(retry_after)
        else MAX_PARSED_RETRY_AFTER_SECONDS
    )
    if clamped <= 0:
        return 0.0
    return clamped * (1.0 + random.random() * 0.2)


def _retry_delay(attempt: int, retry_after: float | None) -> float:
    exponential = min(BACKOFF_BASE_SECONDS * (2**attempt), BACKOFF_CAP_SECONDS) * (0.8 + random.random() * 0.4)
    if retry_after is not None:
        return max(exponential, _retry_after_delay(retry_after))
    return exponential


def _parse_poll_after_seconds(headers: Mapping[str, str]) -> float | None:
    """Parse X-SparkRay-Poll-After-Ms into seconds, clamped safely before scaling."""
    raw: str | None = None
    for key, val in headers.items():
        if key.lower() == "x-sparkray-poll-after-ms":
            raw = val
            break
    if not raw:
        return None
    text = str(raw).strip()
    if not re.fullmatch(r"\d+(?:\.\d+)?", text):
        return None
    ms = float(text)
    if not math.isfinite(ms):
        return POLL_HINT_MAX_SECONDS
    if ms <= 0:
        return None
    return min(ms / 1000.0, POLL_HINT_MAX_SECONDS)


def _poll_delay(
    attempt: int,
    elapsed: float,
    *,
    poll_interval: float | None = None,
    max_poll_interval: float | None = None,
) -> float:
    """Compute the next poll sleep with +/-25% jitter applied after capping.

    Keeps the first 15 s snappy (<= 5 s) before stepping up to 12 s (15-60 s) and 20 s (60 s+),
    while strictly honouring caller-supplied custom intervals.
    """
    if poll_interval is not None and poll_interval > 0:
        initial = poll_interval
        cap = max(initial, max_poll_interval) if (max_poll_interval is not None and max_poll_interval > 0) else initial
    else:
        initial = POLL_START_SECONDS
        if max_poll_interval is not None and max_poll_interval > 0:
            cap = max_poll_interval
        elif elapsed < POLL_FAST_WINDOW_SECONDS:
            cap = min(POLL_FAST_CAP_SECONDS, POLL_MAX_SECONDS)
        elif elapsed < POLL_MID_WINDOW_SECONDS:
            cap = min(POLL_MID_CAP_SECONDS, POLL_MAX_SECONDS)
        else:
            cap = POLL_MAX_SECONDS
    base = min(initial * (POLL_FACTOR**attempt), cap)
    return base * (0.75 + random.random() * 0.5)


async def _read_capped(response: aiohttp.ClientResponse, limit: int) -> bytes:
    buf = bytearray()
    async for chunk in response.content.iter_chunked(DOWNLOAD_CHUNK_BYTES):
        if len(buf) + len(chunk) > limit:
            raise SparkRayApiError(f"the response was larger than the local limit of {limit} bytes")
        buf.extend(chunk)
    return bytes(buf)


async def interruptible_sleep(seconds: float, check: InterruptCheck | None) -> None:
    """Sleep in short slices so a cancel in ComfyUI takes effect within half a second."""
    remaining = max(0.0, seconds)
    while remaining > 0:
        if check is not None:
            check()
        step = min(0.5, remaining)
        await asyncio.sleep(step)
        remaining -= step
    if check is not None:
        check()


_NOT_JSON = object()


def _error_from(status: int, parsed: Any, headers: Mapping[str, str], *, permission: str = "") -> SparkRayApiError:
    """One error type for both dialects."""
    request_id = headers.get("X-SparkRay-Request-Id") or headers.get("X-Request-Id") or ""
    message, code, error_type, reason = "", None, "", ""
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "")
            code = error.get("code") or None
            error_type = str(error.get("type") or "")
        else:
            envelope_code = parsed.get("code")
            if isinstance(envelope_code, int) and not isinstance(envelope_code, bool):
                code = envelope_code
            message = parsed.get("msg") if isinstance(parsed.get("msg"), str) else ""
            data = parsed.get("data")
            if isinstance(data, dict):
                reason = str(data.get("reason") or "")
        request_id = request_id or str(parsed.get("request_id") or "")
    if parsed is _NOT_JSON:
        message = (
            f"SparkRay answered HTTP {status} with a body that is not JSON; a proxy or firewall between "
            "ComfyUI and api.sparkray.ai may be intercepting the request"
        )
    elif not message:
        message = f"SparkRay answered HTTP {status}"
    retry_after = _parse_retry_after(headers.get("Retry-After"))
    kind = PriceChangedError if status == 409 and _detail_code(status, code, message) == 40901 else SparkRayApiError
    return kind(
        message,
        status=status,
        code=code,
        type=error_type,
        reason=reason,
        request_id=request_id,
        retry_after=retry_after,
        permission=permission,
    )


def _parse_time(value: Any) -> datetime | None:
    """RFC 3339, including the nanosecond fractions Python 3.10 cannot read on its own."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip().replace("Z", "+00:00").replace("z", "+00:00")
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def default_wait_seconds(task: Mapping[str, Any] | None) -> float:
    """Until the task's deadline plus a grace period; never less than the grace period."""
    deadline = _parse_time((task or {}).get("deadlineAt"))
    if deadline is None:
        return DEFAULT_DEADLINE_SECONDS + WAIT_GRACE_SECONDS
    remaining = (deadline - datetime.now(timezone.utc)).total_seconds()
    return max(remaining, 0.0) + WAIT_GRACE_SECONDS


@dataclass
class _SharedSessionEntry:
    loop: asyncio.AbstractEventLoop
    session: aiohttp.ClientSession
    refs: int = 0
    pinned: bool = False


_shared_sessions: dict[int, _SharedSessionEntry] = {}
_pinned_loops: set[int] = set()


def _new_client_session() -> aiohttp.ClientSession:
    connector = aiohttp.TCPConnector(
        limit=SHARED_CONNECTOR_LIMIT,
        limit_per_host=SHARED_CONNECTOR_LIMIT_PER_HOST,
        ttl_dns_cache=SHARED_DNS_TTL_SECONDS,
        keepalive_timeout=SHARED_KEEPALIVE_TIMEOUT_SECONDS,
    )
    # trust_env makes HTTPS_PROXY and friends work, which is how most people behind a
    # corporate or regional proxy reach the API at all. DummyCookieJar isolates requests.
    return aiohttp.ClientSession(
        connector=connector,
        trust_env=True,
        cookie_jar=aiohttp.DummyCookieJar(),
        headers={"User-Agent": USER_AGENT},
    )


def pin_shared_session(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Pin the shared session for a long-lived event loop (such as ComfyUI's server loop) so it
    stays open across sequential executions until ``close_shared_session`` is called on shutdown."""
    if loop is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
    loop_id = id(loop)
    _pinned_loops.add(loop_id)
    entry = _shared_sessions.get(loop_id)
    if entry is not None:
        entry.pinned = True


def _get_or_create_shared_entry() -> tuple[int, _SharedSessionEntry]:
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    entry = _shared_sessions.get(loop_id)
    if entry is None or entry.loop is not loop or entry.session.closed:
        entry = _SharedSessionEntry(
            loop=loop,
            session=_new_client_session(),
            refs=0,
            pinned=loop_id in _pinned_loops,
        )
        _shared_sessions[loop_id] = entry
    elif loop_id in _pinned_loops:
        entry.pinned = True
    return loop_id, entry


def get_shared_session() -> aiohttp.ClientSession:
    """Return the loop-bound shared aiohttp ClientSession with a bounded keep-alive pool."""
    _, entry = _get_or_create_shared_entry()
    return entry.session


async def _release_shared_session(loop_id: int) -> None:
    entry = _shared_sessions.get(loop_id)
    if entry is None:
        return
    entry.refs = max(0, entry.refs - 1)
    if entry.refs == 0 and not entry.pinned and loop_id not in _pinned_loops:
        _shared_sessions.pop(loop_id, None)
        if not entry.session.closed:
            await entry.session.close()


async def close_shared_session(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Unpin, close, and remove the shared session bound to ``loop`` (or the current running loop)."""
    if loop is None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
    loop_id = id(loop)
    _pinned_loops.discard(loop_id)
    entry = _shared_sessions.pop(loop_id, None)
    if entry is not None and not entry.session.closed:
        await entry.session.close()


async def close_all_shared_sessions() -> None:
    """Unpin and close every open loop-bound shared session."""
    entries = list(_shared_sessions.values())
    _shared_sessions.clear()
    _pinned_loops.clear()
    for entry in entries:
        if not entry.session.closed:
            await entry.session.close()


class SparkRayClient:
    def __init__(
        self,
        api_key: str,
        base_url: str,
        *,
        interrupt_check: InterruptCheck | None = None,
        session: aiohttp.ClientSession | None = None,
        shared_session: bool = True,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.interrupt_check = interrupt_check
        self._session: aiohttp.ClientSession | None = session
        self._shared_session = shared_session and session is None
        self._owns_session = session is None and not shared_session
        self._acquired_loop_id: int | None = None

    async def __aenter__(self) -> SparkRayClient:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    async def close(self) -> None:
        if self._acquired_loop_id is not None:
            loop_id = self._acquired_loop_id
            self._acquired_loop_id = None
            await _release_shared_session(loop_id)
        if self._owns_session and self._session is not None and not self._session.closed:
            await self._session.close()
        if self._owns_session:
            self._session = None

    def _session_or_new(self) -> aiohttp.ClientSession:
        if self._shared_session:
            loop_id, entry = _get_or_create_shared_entry()
            if self._acquired_loop_id != loop_id:
                entry.refs += 1
                self._acquired_loop_id = loop_id
            return entry.session
        if self._session is None or self._session.closed:
            self._owns_session = True
            self._session = _new_client_session()
        return self._session

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}

    def _check_interrupt(self) -> None:
        if self.interrupt_check is not None:
            self.interrupt_check()

    # -- Requests ---------------------------------------------------------

    async def _call(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
        retry: bool = True,
        retry_network: bool = True,
        authenticated: bool = True,
        envelope: bool = True,
        permission: str = "",
    ) -> Any:
        """Send one request under the retry policy; return the envelope ``data`` or the bare body.

        ``retry`` allows resending on 429 / 5xx answers, ``retry_network`` on network errors and
        timeouts (where it is unknown whether the server acted on the request).
        """
        data, _ = await self._call_with_headers(
            method,
            path,
            body=body,
            headers=headers,
            timeout=timeout,
            retry=retry,
            retry_network=retry_network,
            authenticated=authenticated,
            envelope=envelope,
            permission=permission,
        )
        return data

    async def _call_with_headers(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
        retry: bool = True,
        retry_network: bool = True,
        authenticated: bool = True,
        envelope: bool = True,
        permission: str = "",
    ) -> tuple[Any, dict[str, str]]:
        """Send one request under the retry policy; return ``(data, response_headers)``."""
        session = self._session_or_new()
        request_headers = dict(self._auth_headers() if authenticated else {"Accept": "application/json"})
        request_headers.update(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body, separators=(",", ":")).encode()
            request_headers["Content-Type"] = "application/json"

        max_attempts = MAX_RETRIES + 1 if retry else 1
        for attempt in range(max_attempts):
            self._check_interrupt()
            last = attempt >= max_attempts - 1
            try:
                async with session.request(
                    method,
                    f"{self.base_url}{path}",
                    data=payload,
                    headers=request_headers,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as response:
                    status = response.status
                    response_headers = {k: v for k, v in response.headers.items()}
                    raw = await _read_capped(response, MAX_JSON_BYTES)
            except (aiohttp.ClientError, asyncio.TimeoutError) as error:
                if retry and retry_network and not last:
                    await interruptible_sleep(_retry_delay(attempt, None), self.interrupt_check)
                    continue
                raise SparkRayApiError(
                    f"Could not reach SparkRay ({type(error).__name__})", permission=permission
                ) from None

            try:
                parsed: Any = json.loads(raw) if raw else None
            except (ValueError, UnicodeDecodeError):
                parsed = _NOT_JSON

            ok = 200 <= status < 300 and parsed is not _NOT_JSON
            if ok and envelope:
                ok = isinstance(parsed, dict) and parsed.get("code") == 200
            if ok:
                if not envelope:
                    if not isinstance(parsed, dict):
                        raise SparkRayApiError(f"SparkRay answered HTTP {status} without a JSON object", status=status)
                    return parsed, response_headers
                if "data" not in parsed:
                    raise SparkRayApiError("SparkRay answered without data", status=status)
                return parsed["data"], response_headers

            error = _error_from(status, parsed, response_headers, permission=permission)
            if retry and not last and error.transient and error.status != 0:
                if error.retry_after is not None and error.retry_after > MAX_RETRY_AFTER_SECONDS:
                    raise error
                await interruptible_sleep(_retry_delay(attempt, error.retry_after), self.interrupt_check)
                continue
            raise error
        raise AssertionError("retry loop exited unexpectedly")

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Call an ``/api/v1`` endpoint that answers with the ``{code, msg, data}`` envelope."""
        return await self._call(method, path, envelope=True, **kwargs)

    # -- Catalogue and account --------------------------------------------

    async def list_models(self) -> list[dict[str, Any]]:
        data = await self.request("GET", "/api/v1/models?includeSchema=1", timeout=20)
        items = data.get("items") if isinstance(data, dict) else None
        return [item for item in items or [] if isinstance(item, dict)]

    async def public_catalog(self) -> list[dict[str, Any]]:
        """The anonymous evaluation catalogue; it carries the one-line model summaries."""
        data = await self.request("GET", "/console/v1/catalog/models?locale=en", timeout=20, authenticated=False)
        items = data.get("items") if isinstance(data, dict) else None
        return [item for item in items or [] if isinstance(item, dict)]

    async def balance(self) -> dict[str, Any]:
        """``{balance, available, held, currency}`` as decimal USD strings."""
        return await self.request("GET", "/api/v1/chat/credit", permission="read_balance")

    async def characters(self, cursor: str = "") -> dict[str, Any]:
        params = {"kind": "character", "limit": "100"}
        if cursor:
            params["cursor"] = cursor
        return await self.request(
            "GET", "/api/v1/assets/entities?" + urllib.parse.urlencode(params), permission="read_assets"
        )

    async def character(self, entity_id: str) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", entity_id):
            raise ValueError("Enter a valid Cast character ID.")
        return await self.request("GET", "/api/v1/assets/entities/" + entity_id, permission="read_assets")

    async def prompt_enhance_offer(self) -> dict[str, Any]:
        offer = await self.request("GET", "/console/v1/catalog/prompt-enhance", authenticated=False)
        return offer if isinstance(offer, dict) and offer.get("available") is True else {}

    async def enhance_prompt(
        self, prompt: str, *, task_type: str, approach: str, look: str, idempotency_key: str
    ) -> dict[str, Any]:
        """Paid synchronous rewrite. Never resubmit automatically on an ambiguous outcome."""
        body = {"prompt": prompt, "task": task_type, "approach": approach}
        if look:
            body["look"] = look
        result = await self.request(
            "POST",
            "/api/v1/prompts/enhance",
            body=body,
            headers={"Idempotency-Key": idempotency_key},
            permission="run_models",
            retry=False,
        )
        if not isinstance(result, dict) or not isinstance(result.get("prompt"), str) or not result["prompt"].strip():
            raise SparkRayApiError("The rewrite returned no prompt. Check your task history before retrying.")
        return result

    # -- Tasks ------------------------------------------------------------

    async def quote(self, model: str, input_data: Mapping[str, Any]) -> dict[str, Any]:
        """Free and read-only: the amount that would be reserved for exactly this input."""
        data = await self.request(
            "POST",
            "/api/v1/jobs/quote",
            body={"model": model, "input": dict(input_data)},
            permission="run_models",
        )
        return data if isinstance(data, dict) else {}

    async def create_task(
        self,
        model: str,
        input_data: Mapping[str, Any],
        *,
        idempotency_key: str,
        expected_cost: str | None = None,
    ) -> dict[str, Any]:
        """``POST /v1/tasks``. Every resend of this submission reuses the same key.

        Network errors, 429 and 5xx are resent under the same ``Idempotency-Key``, so the server
        returns the original task instead of creating (and charging) a second one.
        """
        if not idempotency_key:
            raise ValueError("a task is never created without an idempotency key")
        body: dict[str, Any] = {"model": model, "input": dict(input_data)}
        if expected_cost:
            body["expectedCost"] = expected_cost
        task = await self._call(
            "POST",
            "/v1/tasks",
            body=body,
            headers={"Idempotency-Key": idempotency_key},
            envelope=False,
            permission="run_models",
        )
        if not (task.get("taskId") or task.get("id")):
            raise SparkRayApiError("SparkRay accepted the task but returned no task ID", status=202)
        task.setdefault("taskId", task.get("id"))
        return task

    async def get_task(self, task_id: str, *, retry: bool = True) -> dict[str, Any]:
        """``GET /v1/tasks/{id}``. A key only sees the tasks it created; another key's ID is a 404."""
        quoted = urllib.parse.quote(task_id, safe="")
        return await self._call("GET", f"/v1/tasks/{quoted}", envelope=False, permission="read_tasks", retry=retry)

    async def _poll_task(self, task_id: str) -> tuple[dict[str, Any], dict[str, str]]:
        """Single non-retrying poll call used by ``wait_for_task`` so wait never amplifies retries."""
        quoted = urllib.parse.quote(task_id, safe="")
        return await self._call_with_headers(
            "GET",
            f"/v1/tasks/{quoted}",
            envelope=False,
            permission="read_tasks",
            retry=False,
        )

    async def wait_for_task(
        self,
        task_id: str,
        *,
        timeout_seconds: float | None = None,
        poll_interval: float | None = None,
        max_poll_interval: float | None = None,
        on_poll: Callable[[dict[str, Any], float], Awaitable[None] | None] | None = None,
    ) -> dict[str, Any]:
        """Poll until the task is terminal and no output file is still pending.

        Inner ``get_task`` retries are disabled during waiting; transient errors back off with
        jitter and strictly honour ``Retry-After`` (with positive jitter). Non-terminal responses
        honour ``X-SparkRay-Poll-After-Ms`` hints when present, otherwise follow a snappy-then-
        progressive curve up to 20 s (or the caller's custom ``poll_interval`` / ``max_poll_interval``).
        """
        loop = asyncio.get_running_loop()
        started = loop.time()
        budget = timeout_seconds
        attempt = 0
        consecutive_errors = 0
        while True:
            resp_headers: dict[str, str] = {}
            poll_error: SparkRayApiError | None = None
            try:
                task, resp_headers = await self._poll_task(task_id)
            except SparkRayApiError as error:
                if not error.transient:
                    raise
                task = None  # one failed poll is not a failed task
                poll_error = error
            elapsed = loop.time() - started
            if task is not None:
                consecutive_errors = 0
                if budget is None:
                    budget = default_wait_seconds(task)
                if on_poll is not None:
                    result = on_poll(task, elapsed)
                    if asyncio.iscoroutine(result):
                        await result
                state = task.get("state")
                if state in TERMINAL_STATES and not _has_pending_assets(task):
                    return task
                if state not in TERMINAL_STATES and state not in ACTIVE_STATES:
                    raise SparkRayApiError(f"SparkRay reported an unknown state {state!r} for task {task_id}")
                custom_poll = (poll_interval is not None and poll_interval > 0) or (
                    max_poll_interval is not None and max_poll_interval > 0
                )
                hint = None if custom_poll else _parse_poll_after_seconds(resp_headers)
                if hint is not None:
                    # Apply positive jitter (+0..15%) so clients do not synchronize on hints.
                    delay = hint * (1.0 + random.random() * 0.15)
                else:
                    delay = _poll_delay(
                        attempt,
                        elapsed,
                        poll_interval=poll_interval,
                        max_poll_interval=max_poll_interval,
                    )
                attempt += 1
            else:
                consecutive_errors += 1
                base_poll = _poll_delay(
                    attempt,
                    elapsed,
                    poll_interval=poll_interval,
                    max_poll_interval=max_poll_interval,
                )
                err_initial = poll_interval if (poll_interval is not None and poll_interval > 0) else POLL_START_SECONDS
                err_base = min(POLL_ERROR_CAP_SECONDS, err_initial * (2 ** (consecutive_errors - 1)))
                err_delay = err_base * (0.75 + random.random() * 0.5)
                retry_after_delay = (
                    _retry_after_delay(poll_error.retry_after)
                    if (poll_error is not None and poll_error.retry_after is not None)
                    else 0.0
                )
                delay = max(base_poll, err_delay, retry_after_delay)

            limit = budget if budget is not None else DEFAULT_DEADLINE_SECONDS + WAIT_GRACE_SECONDS
            if elapsed + delay > limit:
                raise SparkRayWaitTimeout(task_id, elapsed)
            await interruptible_sleep(delay, self.interrupt_check)

    # -- Files ------------------------------------------------------------

    async def upload(self, data: bytes, content_type: str) -> str:
        """Ticket, PUT and commit. Returns the ``sparkray://`` URI that goes into task input.

        When the PUT itself fails on the network or with a server error, the whole ticket flow is
        restarted once; a ticket is never reused.
        """
        for attempt in range(2):
            try:
                return await self._upload_once(data, content_type)
            except _UploadPutFailed as error:
                if attempt == 1:
                    raise SparkRayApiError(error.message, status=error.status) from None
        raise AssertionError("upload loop exited unexpectedly")

    async def _upload_once(self, data: bytes, content_type: str) -> str:
        ticket = await self.request(
            "POST",
            "/api/v1/common/upload-url",
            body={"contentType": content_type, "bytes": len(data)},
            retry=False,
        )
        max_bytes = ticket.get("maxBytes")
        if isinstance(max_bytes, int) and len(data) > max_bytes:
            raise SparkRayApiError(f"the file is {len(data)} bytes but this upload accepts at most {max_bytes}")
        session = self._session_or_new()
        # Every ticket header goes out exactly as received: Content-Type and Content-Length are
        # both part of the signature. No Authorization header: the signed URL is its own credential,
        # and it is never logged or shown.
        put_headers = {str(k): str(v) for k, v in (ticket.get("headers") or {}).items()}
        try:
            async with session.request(
                str(ticket.get("method") or "PUT"),
                str(ticket["uploadUrl"]),
                data=data,
                headers=put_headers,
                skip_auto_headers=("Content-Type",),
                timeout=aiohttp.ClientTimeout(total=UPLOAD_TIMEOUT_SECONDS),
            ) as response:
                status = response.status
                await response.read()
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise _UploadPutFailed(f"uploading the file failed ({type(error).__name__})", 0) from None
        if status >= 500:
            raise _UploadPutFailed(f"uploading the file failed with HTTP {status}", status)
        if not 200 <= status < 300:
            raise SparkRayApiError(f"uploading the file failed with HTTP {status}", status=status)
        file_id = urllib.parse.quote(str(ticket["fileId"]), safe="")
        committed = await self.request("POST", f"/api/v1/files/{file_id}/commit")
        uri = committed.get("uri") if isinstance(committed, dict) else None
        if not isinstance(uri, str) or not uri:
            raise SparkRayApiError("the upload was committed but no file URI came back")
        return uri

    async def import_file(self, url: str, *, token: str = "") -> str:
        """``POST /api/v1/files/import``: SparkRay downloads a remote weights file once.

        ``url`` is a direct public HTTP(S) URL. ``token`` is accepted only for huggingface.co URLs;
        it is sent for that one download and never stored. Returns the ``sparkray://`` URI.
        """
        body: dict[str, Any] = {"url": url}
        if token:
            body["token"] = token
        data = await self.request(
            "POST", "/api/v1/files/import", body=body, timeout=UPLOAD_TIMEOUT_SECONDS, permission="run_models"
        )
        uri = data.get("uri") if isinstance(data, dict) else None
        if not isinstance(uri, str) or not uri:
            raise SparkRayApiError("SparkRay imported the file but returned no file URI")
        return uri

    async def download_url(self, task_id: str, key: str) -> str:
        """A short-lived signed URL for one output file. Never persist or log it."""
        data = await self.request(
            "POST",
            "/api/v1/common/download-url",
            body={"taskId": task_id, "key": key},
            permission="read_tasks",
        )
        url = data.get("url") if isinstance(data, dict) else None
        if not isinstance(url, str) or not url:
            raise SparkRayApiError("SparkRay returned no download URL for an output file")
        return url

    async def download_file(self, url: str, *, max_bytes: int = MAX_DOWNLOAD_BYTES) -> tuple[bytes, str]:
        """Fetch an output file and its content type. The signed URL is the credential; no key is sent.

        Errors never include the URL: it is a short-lived credential.
        """
        session = self._session_or_new()
        failure = ""
        for attempt in range(MAX_RETRIES + 1):
            self._check_interrupt()
            retry_after: float | None = None
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT_SECONDS)) as response:
                    if 200 <= response.status < 300:
                        content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
                        return await _read_capped(response, max_bytes), content_type
                    if response.status not in RETRYABLE_HTTP:
                        raise SparkRayApiError(
                            f"downloading a result file failed with HTTP {response.status}", status=response.status
                        )
                    retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                    failure = f"HTTP {response.status}"
            except (aiohttp.ClientError, asyncio.TimeoutError) as error:
                failure = type(error).__name__
            if attempt < MAX_RETRIES:
                if retry_after is not None and retry_after > MAX_RETRY_AFTER_SECONDS:
                    break
                await interruptible_sleep(_retry_delay(attempt, retry_after), self.interrupt_check)
        raise SparkRayApiError(f"downloading a result file failed ({failure})")

    async def download_to_file(
        self,
        url: str,
        dest: str | os.PathLike[str] | None = None,
        *,
        max_bytes: int = MAX_DOWNLOAD_BYTES,
        prefix: str = "sparkray-dl-",
        suffix: str = "",
        directory: str | os.PathLike[str] | None = None,
    ) -> tuple[Path, str]:
        """Stream an output file in bounded chunks directly to disk without buffering it in RAM.

        Returns ``(path, content_type)``. When ``dest`` is omitted, a temporary file is created in
        ``directory`` (or the system temp dir). Partial files are removed on failure or retry.
        Errors never include the signed URL.
        """
        session = self._session_or_new()
        failure = ""
        target_dir = Path(directory) if directory is not None else (Path(dest).parent if dest is not None else None)
        if target_dir is not None:
            await asyncio.to_thread(target_dir.mkdir, parents=True, exist_ok=True)

        for attempt in range(MAX_RETRIES + 1):
            self._check_interrupt()
            retry_after: float | None = None
            temp_path: Path | None = None
            handle = None
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT_SECONDS)) as response:
                    if not 200 <= response.status < 300:
                        if response.status not in RETRYABLE_HTTP:
                            raise SparkRayApiError(
                                f"downloading a result file failed with HTTP {response.status}",
                                status=response.status,
                            )
                        retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                        failure = f"HTTP {response.status}"
                    else:
                        content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
                        fd, raw_path = tempfile.mkstemp(
                            prefix=prefix,
                            suffix=suffix,
                            dir=os.fspath(target_dir) if target_dir is not None else None,
                        )
                        temp_path = Path(raw_path)
                        handle = os.fdopen(fd, "wb")
                        total = 0
                        async for chunk in response.content.iter_chunked(DOWNLOAD_CHUNK_BYTES):
                            self._check_interrupt()
                            total += len(chunk)
                            if total > max_bytes:
                                raise SparkRayApiError(
                                    f"the response was larger than the local limit of {max_bytes} bytes"
                                )
                            await asyncio.to_thread(handle.write, chunk)
                        await asyncio.to_thread(handle.close)
                        handle = None
                        if dest is not None:
                            final_path = Path(dest)
                            await asyncio.to_thread(os.replace, temp_path, final_path)
                            return final_path, content_type
                        return temp_path, content_type
            except (aiohttp.ClientError, asyncio.TimeoutError) as error:
                failure = type(error).__name__
            except BaseException:
                if handle is not None:
                    with contextlib.suppress(OSError):
                        handle.close()
                if temp_path is not None:
                    with contextlib.suppress(OSError):
                        temp_path.unlink()
                raise
            finally:
                if handle is not None:
                    with contextlib.suppress(OSError):
                        handle.close()
            if temp_path is not None:
                with contextlib.suppress(OSError):
                    temp_path.unlink()
            if attempt < MAX_RETRIES:
                if retry_after is not None and retry_after > MAX_RETRY_AFTER_SECONDS:
                    break
                await interruptible_sleep(_retry_delay(attempt, retry_after), self.interrupt_check)
        raise SparkRayApiError(f"downloading a result file failed ({failure})")

    async def download(self, url: str, *, max_bytes: int = MAX_DOWNLOAD_BYTES) -> bytes:
        return (await self.download_file(url, max_bytes=max_bytes))[0]

    # -- Chat (OpenAI-compatible surface) ---------------------------------

    async def chat_completion(self, body: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        """``POST /v1/chat/completions``, which is paid.

        Never resent automatically: the answer may already have been produced (and billed) when an
        error comes back, and a resend would be a second paid request.
        """
        return await self._call(
            "POST",
            "/v1/chat/completions",
            body=dict(body),
            headers={"Idempotency-Key": idempotency_key},
            timeout=CHAT_TIMEOUT_SECONDS,
            retry=False,
            envelope=False,
            permission="run_models",
        )


class _UploadPutFailed(Exception):
    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


# -- Task output -----------------------------------------------------------

# Where result lists commonly appear in a task's model-specific output, in the order looked at.
OUTPUT_LIST_KEYS = ("assets", "images", "videos", "audios", "outputs", "files", "resultUrls", "urls", "data")
URL_FIELDS = ("url", "image_url", "imageUrl", "video_url", "videoUrl", "audio_url", "audioUrl", "output_url")
MIME_FIELDS = ("mime", "mimeType", "contentType", "content_type")


def _guess_mime(location: str) -> str:
    path = urllib.parse.urlsplit(location).path if "://" in location else location
    guessed, _ = mimetypes.guess_type(path)
    return guessed or ""


def output_assets(task: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The output files of a task as ``{key, url, mime, pending, unavailable}`` entries.

    The output is model-specific JSON; result lists are looked for under the usual keys. Entries
    are either objects (``key`` and/or a URL field, optional ``mime``) or bare URL strings.
    """
    output = task.get("output")
    slots: list[Any] = []
    if isinstance(output, list):
        slots = output
    elif isinstance(output, Mapping):
        for name in OUTPUT_LIST_KEYS:
            if isinstance(output.get(name), list):
                slots = output[name]
                break
        else:
            if any(isinstance(output.get(field), str) for field in URL_FIELDS):
                slots = [output]
    assets: list[dict[str, Any]] = []
    for slot in slots:
        if isinstance(slot, str):
            if slot.startswith(("https://", "http://")):
                assets.append(
                    {"key": "", "url": slot, "mime": _guess_mime(slot), "pending": False, "unavailable": False}
                )
            continue
        if not isinstance(slot, Mapping):
            continue
        url = next((str(slot[f]) for f in URL_FIELDS if isinstance(slot.get(f), str) and slot.get(f)), "")
        key = str(slot.get("key") or "")
        mime = next((str(slot[f]) for f in MIME_FIELDS if isinstance(slot.get(f), str) and slot.get(f)), "")
        assets.append(
            {
                "key": key,
                "url": url,
                "mime": mime or _guess_mime(key or url),
                "pending": slot.get("pending") is True,
                "unavailable": slot.get("unavailable") is True or not (key or url),
            }
        )
    return assets


def _has_pending_assets(task: Mapping[str, Any]) -> bool:
    """A succeeded task can still have output files that have not landed yet."""
    if task.get("state") != "succeeded":
        return False
    return any(asset["pending"] and not asset["unavailable"] for asset in output_assets(task))


def output_available(task: Mapping[str, Any]) -> bool:
    """Terminal and downloadable are separate facts: purged or expired outputs are gone."""
    return task.get("contentState") not in ("purged", "expired") and task.get("output") is not None


def output_text(task: Mapping[str, Any]) -> str | None:
    output = task.get("output")
    if not isinstance(output, Mapping):
        return None
    text = output.get("text")
    return text if isinstance(text, str) else None
