"""The spend guard on its own: pure Decimal logic, no network."""

import unittest
from decimal import Decimal

from sparkray_nodes import spend


def data(amount="0.05", **extra):
    body = {"currency": "USD", "unit": "image", "quantity": "1", "priceType": "estimate"}
    if amount is not None:
        body["amountUsd"] = amount
    body.update(extra)
    return body


class UsableQuoteTest(unittest.TestCase):
    def test_a_positive_amount_is_usable_and_kept_exactly(self):
        quote = spend.usable_quote(data("0.050000000"))
        self.assertEqual(quote.amount_usd, "0.050000000")
        self.assertEqual(quote.amount, Decimal("0.05"))
        self.assertEqual(quote.worst_case, Decimal("0.05"))

    def test_amount_is_the_fallback_for_amount_usd(self):
        self.assertEqual(spend.usable_quote({"amount": "0.2"}).amount_usd, "0.2")

    def test_anything_without_a_positive_price_is_no_price(self):
        for value in (None, "", "   ", "0", "0.000000000", "-0.01", "abc", "NaN", "Infinity", True, [], {}):
            with self.subTest(value=value):
                self.assertIsNone(spend.usable_quote(data(value)))
        self.assertIsNone(spend.usable_quote(None))
        self.assertIsNone(spend.usable_quote("0.05"))
        self.assertIsNone(spend.usable_quote(data("0.05", currency="EUR")))

    def test_old_field_names_are_not_a_price(self):
        self.assertIsNone(spend.usable_quote({"estimatedCost": "0.05", "maxCharge": "0.08", "quoteId": "q_1"}))

    def test_worst_case_uses_max_amount_when_it_parses(self):
        self.assertEqual(spend.usable_quote(data("0.05", maxAmountUsd="0.08")).worst_case, Decimal("0.08"))
        self.assertEqual(spend.usable_quote(data("0.05", maxAmountUsd="0.01")).worst_case, Decimal("0.05"))
        self.assertEqual(spend.usable_quote(data("0.05", maxAmountUsd="junk")).worst_case, Decimal("0.05"))

    def test_describe_never_invents_a_price(self):
        self.assertEqual(spend.usable_quote(data("0.05")).describe(), "$0.05")
        self.assertEqual(spend.usable_quote(data("0.05", maxAmountUsd="0.08")).describe(), "$0.05 (up to $0.08)")


class CheckTest(unittest.TestCase):
    def test_no_price_blocks_even_with_a_limit(self):
        with self.assertRaises(spend.SpendBlocked) as caught:
            spend.check(None, Decimal("10"))
        self.assertEqual(caught.exception.reason, spend.NO_PRICE)
        self.assertIn("nothing was charged", str(caught.exception))

    def test_no_limit_blocks_and_shows_the_price(self):
        with self.assertRaises(spend.SpendBlocked) as caught:
            spend.check(spend.usable_quote(data("0.05")), None)
        self.assertEqual(caught.exception.reason, spend.NO_LIMIT)
        self.assertIn("$0.05", str(caught.exception))
        self.assertIn(spend.LIMIT_ENV, str(caught.exception))

    def test_over_the_limit_blocks_on_the_worst_case(self):
        quote = spend.usable_quote(data("0.05", maxAmountUsd="0.50"))
        with self.assertRaises(spend.SpendBlocked) as caught:
            spend.check(quote, Decimal("0.10"))
        self.assertEqual(caught.exception.reason, spend.OVER_LIMIT)
        self.assertIn("$0.50", str(caught.exception))

    def test_exactly_at_the_limit_passes_without_float_error(self):
        quote = spend.usable_quote(data("0.3"))
        self.assertIs(spend.check(quote, Decimal("0.1") + Decimal("0.2")), quote)
        tiny = spend.usable_quote(data("0.000000001"))
        self.assertEqual(spend.check(tiny, Decimal("0.000000001")).amount_usd, "0.000000001")

    def test_one_nano_dollar_over_blocks(self):
        with self.assertRaises(spend.SpendBlocked):
            spend.check(spend.usable_quote(data("1.000000001")), Decimal("1"))

    def test_price_changed_and_unavailable_say_nothing_was_charged(self):
        quote = spend.usable_quote(data("0.05"))
        self.assertEqual(spend.price_changed(quote).reason, spend.PRICE_CHANGED)
        self.assertIn("above the quoted $0.05", str(spend.price_changed(quote)))
        self.assertIn("nothing was", str(spend.pricing_unavailable("HTTP 503")))
        self.assertEqual(spend.pricing_unavailable().reason, spend.PRICING_UNAVAILABLE)


if __name__ == "__main__":
    unittest.main()
