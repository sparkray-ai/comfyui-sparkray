"""The spend guard every paid node goes through before anything is created.

The rules are the platform's, identical in every SparkRay SDK, tool and node:

1. A quote is usable only when ``amountUsd`` (falling back to ``amount``) is present, parses as a
   decimal and is above zero. Anything else means *no price*, and no task is created.
2. The worst case is ``max(amountUsd, maxAmountUsd)`` when ``maxAmountUsd`` is present and parses,
   otherwise ``amountUsd``.
3. When the worst case is above the per-run limit, nothing is created.
4. A guarded create sends ``expectedCost`` = ``amountUsd`` exactly as quoted, so the server refuses
   (409) rather than reserve more than that. A refused create is never resubmitted at a new price.

This package goes one step further: a run needs a limit. With no limit set, the node quotes the
run (free), shows the price and stops, so nobody pays for a run whose price they never saw.

Money is compared with ``decimal.Decimal`` only; there is no float anywhere on this path. This
module imports nothing from ComfyUI or aiohttp, so the tests can run it on its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from .pricing import format_usd

LIMIT_SETTING = "Settings > SparkRay > Max cost per run (USD)"
LIMIT_ENV = "SPARKRAY_MAX_COST_PER_RUN"

# Why a run was stopped before anything was created.
NO_LIMIT = "no_limit"
NO_PRICE = "no_price"
OVER_LIMIT = "over_limit"
PRICE_CHANGED = "price_changed"
PRICING_UNAVAILABLE = "pricing_unavailable"


def parse_usd(value: Any) -> Decimal | None:
    """A finite decimal amount, or None. Booleans, blanks and garbage are not money."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        amount = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() else None


@dataclass(frozen=True)
class Quote:
    """A usable quote: what would be reserved, and the most the run could cost."""

    amount_usd: str  # exactly as quoted; sent back as expectedCost
    amount: Decimal
    worst_case: Decimal
    unit: str = ""
    quantity: Any = None

    @property
    def has_higher_worst_case(self) -> bool:
        return self.worst_case > self.amount

    def describe(self) -> str:
        """``$0.05`` or ``$0.05 (up to $0.08)``."""
        text = format_usd(self.amount_usd)
        if self.has_higher_worst_case:
            text += f" (up to {format_usd(self.worst_case)})"
        return text


def usable_quote(data: Any) -> Quote | None:
    """The quote, or None when it carries no usable price (rule 1)."""
    if not isinstance(data, dict):
        return None
    currency = data.get("currency")
    if currency not in (None, "", "USD"):
        return None
    raw = data.get("amountUsd")
    if raw in (None, ""):
        raw = data.get("amount")
    amount = parse_usd(raw)
    if amount is None or amount <= 0:
        return None
    worst = amount
    ceiling = parse_usd(data.get("maxAmountUsd"))
    if ceiling is not None and ceiling > worst:
        worst = ceiling
    return Quote(
        amount_usd=str(raw).strip(),
        amount=amount,
        worst_case=worst,
        unit=str(data.get("unit") or ""),
        quantity=data.get("quantity"),
    )


class SpendBlocked(RuntimeError):
    """The run was stopped before anything was created; nothing was reserved or charged."""

    def __init__(self, reason: str, message: str, *, quote: Quote | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.quote = quote


def check(quote: Quote | None, limit: Decimal | None) -> Quote:
    """Return the quote when the run may be created; raise SpendBlocked otherwise."""
    if quote is None:
        raise SpendBlocked(
            NO_PRICE,
            "SparkRay returned no usable price for this run, so it was not submitted and nothing "
            "was charged. Run the node again in a moment.",
        )
    if limit is None:
        raise SpendBlocked(
            NO_LIMIT,
            f"This run is quoted at {quote.describe()}. It was not submitted: set a spending limit "
            f"first in {LIMIT_SETTING} or with the {LIMIT_ENV} environment variable, then run the "
            "node again.",
            quote=quote,
        )
    if quote.worst_case > limit:
        raise SpendBlocked(
            OVER_LIMIT,
            f"This run could cost up to {format_usd(quote.worst_case)}, above your limit of "
            f"{format_usd(limit)} per run. It was not submitted and nothing was charged. Raise the "
            f"limit in {LIMIT_SETTING}, or pick cheaper options on the node.",
            quote=quote,
        )
    return quote


def price_changed(quote: Quote | None) -> SpendBlocked:
    quoted = f" above the quoted {format_usd(quote.amount_usd)}" if quote is not None else ""
    return SpendBlocked(
        PRICE_CHANGED,
        f"The price of this run went up{quoted} before it started, so SparkRay did not create it and "
        "nothing was charged. Run the node again to see the new price.",
        quote=quote,
    )


def pricing_unavailable(detail: str = "") -> SpendBlocked:
    suffix = f" ({detail})" if detail else ""
    return SpendBlocked(
        PRICING_UNAVAILABLE,
        "SparkRay could not price this run right now, so it was not submitted and nothing was "
        f"charged. Try again in a moment.{suffix}",
    )
