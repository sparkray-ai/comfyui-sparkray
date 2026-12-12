"""One paid run end to end against the local fake API: quote, guard, create, wait.

These are the cases of the spend guard table in the README. "Nothing created" is asserted the
only way that counts: the fake API never saw a ``POST /v1/tasks``.
"""

import unittest
from decimal import Decimal

try:
    from aiohttp import web
except ImportError:  # pragma: no cover
    web = None

if web is not None:
    from sparkray_nodes import runner, spend
    from sparkray_nodes.client import SparkRayApiError, SparkRayClient, SparkRayTaskFailed, SparkRayWaitTimeout
    from tests.fake_api import ACCEPTED, FAKE_KEY, FakeApi, envelope, quote, task_record, v1_error
    from tests.test_client import fast_timing

LIMIT = Decimal("1.00")
PAYLOAD = {"prompt": "a lantern"}


@unittest.skipIf(web is None, "aiohttp is not installed")
class RunnerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fast_timing(self)
        runner._attempts.clear()
        self.addCleanup(runner._attempts.clear)
        self.api = FakeApi()
        self.client = SparkRayClient(FAKE_KEY, await self.api.start())
        self.lines = []
        self.api.replies["create"] = [ACCEPTED]
        self.api.replies["task"] = [(200, task_record("succeeded"))]

    async def asyncTearDown(self):
        await self.client.close()
        await self.api.stop()

    async def run_once(self, limit=LIMIT, payload=PAYLOAD, run="run-1"):
        return await runner.run_paid_task(
            self.client, "acme/model/text-to-image", payload, limit=limit, run=run, show=self.lines.append
        )

    def created(self):
        return self.api.calls("create")

    async def blocked(self, reason, **kwargs):
        with self.assertRaises(spend.SpendBlocked) as caught:
            await self.run_once(**kwargs)
        self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(self.created(), [], "a blocked run must not create a task")
        return caught.exception

    # -- Limit set ------------------------------------------------------------

    async def test_usable_quote_within_limit_creates_once_with_expected_cost(self):
        self.api.replies["quote"] = [(200, quote("0.050000000"))]
        task = await self.run_once()
        self.assertEqual(task["state"], "succeeded")
        (call,) = self.created()
        self.assertEqual(call["body"]["expectedCost"], "0.050000000")
        self.assertEqual(call["body"]["input"], PAYLOAD)
        self.assertTrue(call["headers"]["Idempotency-Key"])
        self.assertTrue(any("Quoted $0.05" in line for line in self.lines))
        self.assertTrue(any("Reserved $0.05" in line for line in self.lines))
        self.assertIsNone(runner.pending_attempt("run-1"))

    async def test_missing_amount_blocks(self):
        self.api.replies["quote"] = [(200, quote(None))]
        await self.blocked(spend.NO_PRICE)

    async def test_zero_amount_blocks(self):
        self.api.replies["quote"] = [(200, quote("0"))]
        await self.blocked(spend.NO_PRICE)

    async def test_malformed_amount_blocks(self):
        self.api.replies["quote"] = [(200, quote("about a dime"))]
        await self.blocked(spend.NO_PRICE)

    async def test_old_quote_fields_block(self):
        self.api.replies["quote"] = [(200, envelope({"quoteId": "q_1", "estimatedCost": "0.05", "maxCharge": "0.05"}))]
        await self.blocked(spend.NO_PRICE)

    async def test_over_limit_blocks(self):
        self.api.replies["quote"] = [(200, quote("1.50"))]
        error = await self.blocked(spend.OVER_LIMIT)
        self.assertIn("$1.50", str(error))

    async def test_worst_case_over_limit_blocks(self):
        self.api.replies["quote"] = [(200, quote("0.50", maxAmountUsd="2.00"))]
        await self.blocked(spend.OVER_LIMIT)

    async def test_pricing_unavailable_blocks(self):
        self.api.replies["quote"] = [(503, envelope(code=503, msg="pricing is temporarily unavailable"))]
        await self.blocked(spend.PRICING_UNAVAILABLE)
        self.assertEqual(len(self.api.calls("quote")), 3, "a free quote is retried within the policy")

    async def test_quote_unreachable_blocks(self):
        await self.api.stop()
        await self.blocked(spend.PRICING_UNAVAILABLE)

    async def test_a_refused_quote_is_raised_and_creates_nothing(self):
        self.api.replies["quote"] = [(403, envelope(code=40301, msg="model not allowed for this API key"))]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.run_once()
        self.assertEqual(caught.exception.detail_code, 40301)
        self.assertEqual(self.created(), [])

    async def test_price_changed_stops_and_never_resubmits(self):
        self.api.replies["quote"] = [(200, quote("0.05"))]
        self.api.replies["create"] = [(409, v1_error("review the updated price"))]
        with self.assertRaises(spend.SpendBlocked) as caught:
            await self.run_once()
        self.assertEqual(caught.exception.reason, spend.PRICE_CHANGED)
        self.assertEqual(len(self.created()), 1)
        self.assertEqual(len(self.api.calls("quote")), 1, "no second quote at a new price")
        self.assertIsNone(runner.pending_attempt("run-1"))

    # -- No limit -------------------------------------------------------------

    async def test_no_limit_quotes_shows_the_price_and_creates_nothing(self):
        self.api.replies["quote"] = [(200, quote("0.05"))]
        error = await self.blocked(spend.NO_LIMIT, limit=None)
        self.assertIn("$0.05", str(error))
        self.assertEqual(len(self.api.calls("quote")), 1)

    async def test_no_limit_and_no_price_creates_nothing(self):
        self.api.replies["quote"] = [(200, quote(None))]
        await self.blocked(spend.NO_PRICE, limit=None)

    async def test_no_limit_and_pricing_unavailable_creates_nothing(self):
        self.api.replies["quote"] = [(503, envelope(code=503, msg="unavailable"))]
        await self.blocked(spend.PRICING_UNAVAILABLE, limit=None)

    # -- Idempotency ----------------------------------------------------------

    async def test_an_ambiguous_create_is_resent_with_the_same_key_on_the_next_run(self):
        self.api.replies["quote"] = [(200, quote("0.05"))]
        self.api.replies["create"] = [(503, ""), (503, ""), (503, ""), ACCEPTED]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.run_once()
        self.assertIn("not known whether SparkRay created the task", str(caught.exception))
        self.assertIsNotNone(runner.pending_attempt("run-1"))
        await self.run_once()  # the user queues the same run again
        keys = {call["headers"]["Idempotency-Key"] for call in self.created()}
        bodies = {str(call["body"]) for call in self.created()}
        self.assertEqual(len(keys), 1, "every resend of one logical create uses one key")
        self.assertEqual(len(bodies), 1, "and exactly the same request")
        self.assertIsNone(runner.pending_attempt("run-1"))

    async def test_a_wait_timeout_keeps_the_key_and_carries_the_task_id(self):
        self.api.replies["quote"] = [(200, quote("0.05"))]
        self.api.replies["task"] = [(200, task_record("running", settled=False))]
        with self.assertRaises(SparkRayWaitTimeout) as caught:
            await runner.run_paid_task(
                self.client, "acme/m", PAYLOAD, limit=LIMIT, run="run-1", show=self.lines.append, timeout_seconds=0.0001
            )
        self.assertEqual(caught.exception.task_id, "sr_1")
        self.assertEqual(runner.pending_attempt("run-1").task_id, "sr_1")
        first_key = self.created()[0]["headers"]["Idempotency-Key"]
        self.api.replies["task"] = [(200, task_record("succeeded"))]
        await self.run_once()
        self.assertEqual(self.created()[1]["headers"]["Idempotency-Key"], first_key)
        self.assertTrue(any("Picked up" in line for line in self.lines))

    async def test_a_changed_input_gets_a_new_key(self):
        self.api.replies["quote"] = [(200, quote("0.05"))]
        await self.run_once(run=runner.fingerprint(FAKE_KEY, "7", "acme/m", PAYLOAD))
        await self.run_once(run=runner.fingerprint(FAKE_KEY, "7", "acme/m", {"prompt": "another"}))
        keys = [call["headers"]["Idempotency-Key"] for call in self.created()]
        self.assertEqual(len(set(keys)), 2)

    async def test_a_definitive_refusal_forgets_the_key(self):
        self.api.replies["quote"] = [(200, quote("0.05"))]
        self.api.replies["create"] = [(402, v1_error("insufficient balance"))]
        with self.assertRaises(SparkRayApiError):
            await self.run_once()
        self.assertIsNone(runner.pending_attempt("run-1"))

    async def test_a_resend_is_not_sent_above_a_lowered_limit(self):
        self.api.replies["quote"] = [(200, quote("0.80"))]
        self.api.replies["create"] = [(503, "")]
        with self.assertRaises(SparkRayApiError):
            await self.run_once()
        sent = len(self.created())
        self.api.replies["quote"] = [(200, quote("0.40"))]
        with self.assertRaises(spend.SpendBlocked):
            await self.run_once(limit=Decimal("0.50"))
        self.assertEqual(len(self.created()), sent)

    def test_fingerprint_separates_runs(self):
        base = runner.fingerprint(FAKE_KEY, "7", "acme/m", PAYLOAD, 0)
        self.assertEqual(base, runner.fingerprint(FAKE_KEY, "7", "acme/m", dict(PAYLOAD), 0))
        for other in (
            runner.fingerprint(FAKE_KEY, "8", "acme/m", PAYLOAD, 0),
            runner.fingerprint(FAKE_KEY, "7", "acme/n", PAYLOAD, 0),
            runner.fingerprint(FAKE_KEY, "7", "acme/m", PAYLOAD, 1),
            runner.fingerprint("sk-sr-test_1111", "7", "acme/m", PAYLOAD, 0),
        ):
            self.assertNotEqual(base, other)

    # -- Results --------------------------------------------------------------

    async def test_a_failed_task_raises_with_its_fields(self):
        self.api.replies["quote"] = [(200, quote("0.05"))]
        self.api.replies["task"] = [(200, task_record("failed", errorCode="model_error", errorMessage="it broke"))]
        with self.assertRaises(SparkRayTaskFailed) as caught:
            await self.run_once()
        self.assertEqual(caught.exception.error_code, "model_error")
        self.assertIsNone(runner.pending_attempt("run-1"))

    async def test_purged_output_is_not_reported_as_downloadable(self):
        self.api.replies["quote"] = [(200, quote("0.05"))]
        self.api.replies["task"] = [(200, task_record("succeeded", contentState="purged"))]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.run_once()
        self.assertEqual(caught.exception.status, 410)

    def test_charge_line_never_calls_a_hold_a_charge(self):
        self.assertEqual(runner.charge_line({"cost": "0.05", "settled": True}), "Charged $0.05")
        self.assertEqual(runner.charge_line({"cost": "0.05", "settled": False}), "Held $0.05 (not final)")
        self.assertEqual(runner.charge_line({"settled": True}), "")


if __name__ == "__main__":
    unittest.main()
