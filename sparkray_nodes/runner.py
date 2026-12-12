"""One paid run: quote, check, create, wait. Imports nothing from ComfyUI, so it is tested on its own.

The order never changes: the quote (free) comes first, the spend guard in ``spend`` decides, and
only then is the task created, with ``expectedCost`` set to the quoted amount.

Idempotency across ComfyUI runs
-------------------------------
ComfyUI reuses a node's cached result while its inputs stay the same, so a node that succeeded
does not run (or bill) again. A node that failed is not cached: queueing again runs it again.
That is the case to protect. When creating a task ends ambiguously (a network error, a timeout,
a server error) or the wait is cut short (wait timeout, cancel), the next run of the same node
with the same inputs reuses the same ``Idempotency-Key`` and the same request, so SparkRay
returns the task it already has instead of creating and charging a second one. Any change to the
inputs (prompt, options, seed, uploaded files) is a different request and gets a new key. A run
that ended definitively (finished, failed, refused) forgets its key, so queueing it again is a
deliberate new run. The memory is per ComfyUI process; after a restart, use the task ID with the
SparkRay Task Result node instead of queueing the run again.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from . import spend
from .client import (
    PriceChangedError,
    SparkRayApiError,
    SparkRayClient,
    SparkRayTaskFailed,
    SparkRayWaitTimeout,
    output_available,
)
from .pricing import format_usd

Show = Callable[[str], None]

# Unfinished attempts are remembered this long, and at most this many, per ComfyUI process.
ATTEMPT_MEMORY_SECONDS = 24 * 3600
ATTEMPT_MEMORY_SIZE = 512


@dataclass
class Attempt:
    key: str
    expected_cost: str
    started: float
    task_id: str = ""


_attempts: dict[str, Attempt] = {}


def fingerprint(api_key: str, node_id: str | None, model_id: str, payload: Mapping[str, Any], extra: Any = None) -> str:
    """Identifies one logical run: same key, node, model, inputs and rerun seed."""
    account = hashlib.sha256(api_key.encode()).hexdigest()[:16]
    blob = json.dumps(
        {"account": account, "node": node_id or "", "model": model_id, "input": payload, "extra": extra},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _prune(now: float) -> None:
    for name in [n for n, a in _attempts.items() if now - a.started > ATTEMPT_MEMORY_SECONDS]:
        del _attempts[name]
    while len(_attempts) >= ATTEMPT_MEMORY_SIZE:
        del _attempts[min(_attempts, key=lambda n: _attempts[n].started)]


def pending_attempt(run: str) -> Attempt | None:
    return _attempts.get(run)


def forget(run: str) -> None:
    _attempts.pop(run, None)


def _begin(run: str, quote: spend.Quote, limit: Decimal) -> Attempt:
    """The attempt to send: the unfinished one for this run, or a new one."""
    previous = _attempts.get(run)
    if previous is not None:
        stored = spend.parse_usd(previous.expected_cost)
        if stored is not None and stored <= limit:
            return previous
        # The earlier request was priced above today's limit; never resend it.
        raise spend.SpendBlocked(
            spend.OVER_LIMIT,
            f"An earlier attempt of this run was priced at {format_usd(previous.expected_cost)}, above your limit "
            f"of {format_usd(limit)} per run, so it was not sent again. Raise the limit, or change an input to "
            "start a new run.",
            quote=quote,
        )
    now = time.monotonic()
    _prune(now)
    attempt = Attempt(key=str(uuid.uuid4()), expected_cost=quote.amount_usd, started=now)
    _attempts[run] = attempt
    return attempt


def _ambiguous(error: SparkRayApiError) -> bool:
    """True when it is unknown whether SparkRay created the task."""
    return error.status == 0 or error.status >= 500


async def quote_checked(
    client: SparkRayClient, model_id: str, payload: Mapping[str, Any], limit: Decimal | None
) -> spend.Quote:
    """Quote the run and apply the spend guard. Raises SpendBlocked when nothing may be created."""
    try:
        raw = await client.quote(model_id, payload)
    except SparkRayApiError as error:
        if error.transient:
            raise spend.pricing_unavailable(error.message) from None
        raise
    return spend.check(spend.usable_quote(raw), limit)


async def run_paid_task(
    client: SparkRayClient,
    model_id: str,
    payload: Mapping[str, Any],
    *,
    limit: Decimal | None,
    run: str,
    show: Show,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Quote, check, create and wait. Returns the finished task record (state ``succeeded``).

    Raises SpendBlocked (nothing created), SparkRayApiError, SparkRayWaitTimeout (carries the
    task ID; the task keeps running) or SparkRayTaskFailed.
    """
    show("Getting a price...")
    quote = await quote_checked(client, model_id, payload, limit)
    assert limit is not None  # check() refuses a run without a limit
    attempt = _begin(run, quote, limit)
    resumed = bool(attempt.task_id)
    show(f"Quoted {quote.describe()}, limit {format_usd(limit)}. Submitting...")

    try:
        created = await client.create_task(
            model_id, payload, idempotency_key=attempt.key, expected_cost=attempt.expected_cost
        )
    except PriceChangedError:
        forget(run)
        raise spend.price_changed(quote) from None
    except SparkRayApiError as error:
        if not _ambiguous(error):
            forget(run)
            raise
        raise SparkRayApiError(
            f"{error.message}. It is not known whether SparkRay created the task. Queue the run again without "
            "changing it: the same request is sent again, so an existing task is picked up rather than created "
            "and charged a second time",
            status=error.status,
            code=error.code,
            type=error.type,
            reason=error.reason,
            request_id=error.request_id,
        ) from None

    task_id = str(created.get("taskId") or "")
    attempt.task_id = task_id
    reserved = created.get("estimatedCost")
    held = f"Reserved {format_usd(reserved)}" if spend.parse_usd(reserved) is not None else "Submitted"
    show(f"{'Picked up' if resumed else held}. Task {task_id}")

    def on_poll(record: dict[str, Any], elapsed: float) -> None:
        state = str(record.get("state") or "")
        if record.get("errorCode") == "review_pending" and state not in ("succeeded", "failed", "expired", "canceled"):
            label = "Being verified"
        else:
            label = {"queued": "Queued", "running": "Generating"}.get(state, state.capitalize())
        show(f"{label} {int(elapsed)}s. {held}\nTask {task_id}")

    try:
        final = await client.wait_for_task(task_id, timeout_seconds=timeout_seconds, on_poll=on_poll)
    except SparkRayWaitTimeout:
        show(f"Still running. Task {task_id}")
        raise
    except SparkRayApiError as error:
        if error.status == 404:
            forget(run)
        raise
    forget(run)
    if final.get("state") != "succeeded":
        show(f"Failed: {final.get('errorCode') or final.get('state')}\nTask {task_id}")
        raise SparkRayTaskFailed(final)
    if not output_available(final):
        raise SparkRayApiError(
            f"Task {task_id} succeeded, but its output files are no longer available ({final.get('contentState')})",
            status=410,
        )
    return final


def charge_line(task: Mapping[str, Any]) -> str:
    """``Charged $0.05`` once settled, ``Held $0.05 (not final)`` before; never a made-up amount."""
    cost = task.get("cost")
    if spend.parse_usd(cost) is None:
        return ""
    if task.get("settled") is True:
        return f"Charged {format_usd(cost)}"
    return f"Held {format_usd(cost)} (not final)"
