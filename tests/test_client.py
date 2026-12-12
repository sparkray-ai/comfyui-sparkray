"""The HTTP client against a local fake of the API. Needs aiohttp, which ComfyUI ships."""

import unittest
from unittest import mock

try:
    from aiohttp import web
except ImportError:  # pragma: no cover - only when run outside a ComfyUI environment
    web = None

if web is not None:
    from sparkray_nodes import client as client_module
    from sparkray_nodes.client import (
        PriceChangedError,
        SparkRayApiError,
        SparkRayClient,
        SparkRayTaskFailed,
        SparkRayWaitTimeout,
        default_wait_seconds,
        output_assets,
        output_available,
    )
    from tests.fake_api import ACCEPTED, FAKE_KEY, FakeApi, envelope, task_record, v1_error


def fast_timing(test):
    """No real sleeping: backoff and polling intervals shrink to a millisecond."""
    for name, value in (("BACKOFF_BASE_SECONDS", 0.001), ("BACKOFF_CAP_SECONDS", 0.001), ("POLL_START_SECONDS", 0.001)):
        patcher = mock.patch.object(client_module, name, value)
        patcher.start()
        test.addCleanup(patcher.stop)


@unittest.skipIf(web is None, "aiohttp is not installed")
class ClientTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fast_timing(self)
        self.api = FakeApi()
        base = await self.api.start()
        self.client = SparkRayClient(FAKE_KEY, base)

    async def asyncTearDown(self):
        await self.client.close()
        await self.api.stop()


class RetryTest(ClientTestBase):
    async def test_a_read_is_retried_after_a_503(self):
        self.api.replies["models"] = [
            (503, envelope(code=503, msg="unavailable"), {"Retry-After": "0"}),
            (200, envelope({"items": [{"model": "a/b/c"}]})),
        ]
        self.assertEqual(await self.client.list_models(), [{"model": "a/b/c"}])
        call = self.api.calls("models")[0]
        self.assertEqual(call["headers"]["Authorization"], f"Bearer {FAKE_KEY}")
        self.assertTrue(call["headers"]["User-Agent"].startswith("SparkRay-ComfyUI/"))
        self.assertEqual(len(self.api.calls("models")), 2)

    async def test_retries_are_bounded(self):
        self.api.replies["models"] = [(502, "bad gateway")]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.client.list_models()
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(len(self.api.calls("models")), client_module.MAX_RETRIES + 1)

    async def test_a_long_retry_after_is_surfaced_not_slept(self):
        self.api.replies["models"] = [(429, envelope(code=429, msg="rate limited"), {"Retry-After": "120"})]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.client.list_models()
        self.assertEqual(caught.exception.retry_after, 120)
        self.assertEqual(len(self.api.calls("models")), 1)

    async def test_other_4xx_is_never_retried(self):
        self.api.replies["models"] = [(403, envelope(code=403, msg="forbidden"))]
        with self.assertRaises(SparkRayApiError):
            await self.client.list_models()
        self.assertEqual(len(self.api.calls("models")), 1)


class CreateTaskTest(ClientTestBase):
    async def test_unified_create_returns_the_top_level_task_id(self):
        self.api.replies["create"] = [ACCEPTED]
        task = await self.client.create_task("acme/m", {"prompt": "p"}, idempotency_key="key-1", expected_cost="0.05")
        self.assertEqual(task["taskId"], "sr_1")
        call = self.api.calls("create")[0]
        self.assertEqual(call["path"], "/v1/tasks")
        self.assertEqual(call["body"], {"model": "acme/m", "input": {"prompt": "p"}, "expectedCost": "0.05"})
        self.assertEqual(call["headers"]["Idempotency-Key"], "key-1")

    async def test_a_resend_keeps_the_idempotency_key(self):
        self.api.replies["create"] = [(503, v1_error("busy"), {"Retry-After": "0"}), (500, ""), ACCEPTED]
        task = await self.client.create_task("acme/m", {}, idempotency_key="key-2")
        self.assertEqual(task["taskId"], "sr_1")
        self.assertEqual([c["headers"]["Idempotency-Key"] for c in self.api.calls("create")], ["key-2"] * 3)

    async def test_create_needs_an_idempotency_key(self):
        with self.assertRaises(ValueError):
            await self.client.create_task("acme/m", {}, idempotency_key="")
        self.assertEqual(self.api.calls("create"), [])

    async def test_price_changed_is_typed_and_sent_once(self):
        self.api.replies["create"] = [(409, v1_error("review the updated price"), {"X-SparkRay-Request-Id": "req_9"})]
        with self.assertRaises(PriceChangedError) as caught:
            await self.client.create_task("acme/m", {}, idempotency_key="key-3", expected_cost="0.05")
        error = caught.exception
        self.assertEqual((error.status, error.code, error.type), (409, "task_creation_failed", "api_error"))
        self.assertEqual(error.request_id, "req_9")
        self.assertEqual(error.detail_code, 40901)
        self.assertEqual(len(self.api.calls("create")), 1)

    async def test_too_many_active_tasks_is_not_retried(self):
        self.api.replies["create"] = [(429, v1_error("too many active tasks, wait for a running task to finish"))]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.client.create_task("acme/m", {}, idempotency_key="key-4")
        self.assertTrue(caught.exception.too_many_active_tasks)
        self.assertIn("Wait for one to finish", caught.exception.recovery)
        self.assertEqual(len(self.api.calls("create")), 1)

    async def test_insufficient_balance_says_top_up(self):
        self.api.replies["create"] = [(402, v1_error("insufficient balance"))]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.client.create_task("acme/m", {}, idempotency_key="key-5")
        self.assertEqual(caught.exception.detail_code, 40201)
        self.assertIn("Top up", str(caught.exception))
        self.assertEqual(len(self.api.calls("create")), 1)

    async def test_a_reply_without_task_id_is_an_error(self):
        self.api.replies["create"] = [(202, {"state": "queued"})]
        with self.assertRaises(SparkRayApiError):
            await self.client.create_task("acme/m", {}, idempotency_key="key-6")


class ErrorDialectTest(ClientTestBase):
    async def test_envelope_error_exposes_code_reason_and_request_id(self):
        self.api.replies["quote"] = [(400, envelope(code=400, msg="bad request", reason="QUOTE_REQUIRED"))]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.client.quote("acme/m", {})
        error = caught.exception
        self.assertEqual(
            (error.status, error.code, error.reason, error.request_id), (400, 400, "QUOTE_REQUIRED", "req_env")
        )
        self.assertIn("req_env", str(error))

    async def test_business_codes_map_to_an_action(self):
        cases = {
            40201: "Top up",
            40202: "spend cap",
            40301: "not allowed to use this model",
            42901: "Too many tasks",
        }
        for code, words in cases.items():
            with self.subTest(code=code):
                self.api.replies["quote"] = [(code // 100, envelope(code=code, msg="refused"))]
                with self.assertRaises(SparkRayApiError) as caught:
                    await self.client.quote("acme/m", {})
                self.assertIn(words, caught.exception.recovery)

    async def test_missing_permission_names_it_and_does_not_suggest_top_up(self):
        self.api.replies["balance"] = [(403, v1_error("forbidden", type="permission_error", code="forbidden"))]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.client.balance()
        self.assertIn("read_balance", caught.exception.recovery)
        self.assertNotIn("Top up", caught.exception.recovery)

    async def test_auth_failure_says_how_to_set_the_key(self):
        self.api.replies["balance"] = [
            (401, v1_error("invalid api key", type="authentication_error", code="invalid_api_key"))
        ]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.client.balance()
        self.assertIn("SPARKRAY_API_KEY", caught.exception.recovery)

    async def test_a_non_json_body_is_a_typed_error(self):
        self.api.replies["balance"] = [(403, "<html>blocked</html>")]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.client.balance()
        self.assertIn("proxy or firewall", caught.exception.message)

    async def test_a_200_envelope_with_an_error_code_is_an_error(self):
        self.api.replies["balance"] = [(200, envelope(code=40201, msg="insufficient balance"))]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.client.balance()
        self.assertEqual(caught.exception.code, 40201)


class UploadTest(ClientTestBase):
    def ticket(self, max_bytes=1024):
        return (
            200,
            envelope(
                {
                    "fileId": "fil_1",
                    "uploadUrl": f"{self.api.base}/storage/object",
                    "method": "PUT",
                    "headers": {"Content-Type": "image/png", "X-Signed": "yes"},
                    "maxBytes": max_bytes,
                }
            ),
        )

    async def test_upload_sends_ticket_headers_and_no_key(self):
        self.api.replies["ticket"] = [self.ticket()]
        self.api.replies["put"] = [(200, "")]
        self.api.replies["commit"] = [(200, envelope({"uri": "sparkray://f/fil_1", "status": "ready"}))]
        self.assertEqual(await self.client.upload(b"\x89PNG-bytes", "image/png"), "sparkray://f/fil_1")
        put = self.api.calls("put")[0]
        self.assertEqual(put["headers"]["X-Signed"], "yes")
        self.assertEqual(put["headers"]["Content-Type"], "image/png")
        self.assertNotIn("Authorization", put["headers"])
        self.assertEqual(put["raw"], b"\x89PNG-bytes")

    async def test_a_failed_put_restarts_the_ticket_flow_once(self):
        self.api.replies["ticket"] = [self.ticket()]
        self.api.replies["put"] = [(503, ""), (200, "")]
        self.api.replies["commit"] = [(200, envelope({"uri": "sparkray://f/fil_1"}))]
        self.assertEqual(await self.client.upload(b"x", "image/png"), "sparkray://f/fil_1")
        self.assertEqual(len(self.api.calls("ticket")), 2)

    async def test_upload_refuses_oversized_bytes(self):
        self.api.replies["ticket"] = [self.ticket()]
        with self.assertRaises(SparkRayApiError):
            await self.client.upload(b"x" * 2048, "image/png")
        self.assertEqual(self.api.calls("put"), [])

    async def test_import_sends_the_token_only_when_given(self):
        self.api.replies["import"] = [(200, envelope({"uri": "sparkray://f/fil_2", "status": "ready"}))]
        url = "https://huggingface.co/acme/lora/resolve/main/w.safetensors"
        self.assertEqual(await self.client.import_file(url, token="hf_test_0000"), "sparkray://f/fil_2")
        self.assertEqual(await self.client.import_file(url), "sparkray://f/fil_2")
        first, second = (c["body"] for c in self.api.calls("import"))
        self.assertEqual(first, {"url": url, "token": "hf_test_0000"})
        self.assertEqual(second, {"url": url})


class DownloadTest(ClientTestBase):
    async def test_download_url_then_file_without_the_key(self):
        signed = f"{self.api.base}/files/out.png?sig=secret"
        self.api.replies["download-url"] = [(200, envelope({"key": "out/0.png", "url": signed, "expiresAt": "x"}))]
        self.api.replies["file"] = [(200, b"PNGDATA", {"Content-Type": "image/png"})]
        url = await self.client.download_url("sr_1", "out/0.png")
        self.assertEqual(self.api.calls("download-url")[0]["body"], {"taskId": "sr_1", "key": "out/0.png"})
        data, content_type = await self.client.download_file(url)
        self.assertEqual((data, content_type), (b"PNGDATA", "image/png"))
        self.assertNotIn("Authorization", self.api.calls("file")[0]["headers"])

    async def test_a_download_error_never_shows_the_signed_url(self):
        self.api.replies["file"] = [(403, "denied")]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.client.download(f"{self.api.base}/files/out.png?sig=secret")
        self.assertNotIn("secret", str(caught.exception))


class WaitTest(ClientTestBase):
    async def test_review_pending_keeps_polling_until_the_output_lands(self):
        pending = {"assets": [{"key": "out/0.png", "mime": "image/png", "pending": True}]}
        self.api.replies["task"] = [
            (200, task_record("queued", errorCode="review_pending", output=None)),
            (503, v1_error("unavailable", code="unavailable")),
            (200, task_record("succeeded", output=pending)),
            (200, task_record("succeeded")),
        ]
        states = []
        task = await self.client.wait_for_task(
            "sr_1", timeout_seconds=30, on_poll=lambda t, _: states.append(t["state"])
        )
        self.assertEqual(task["output"]["assets"][0]["key"], "out/0.png")
        self.assertEqual(states, ["queued", "succeeded", "succeeded"])
        self.assertEqual(self.api.calls("task")[0]["path"], "/v1/tasks/sr_1")

    async def test_failed_is_terminal(self):
        self.api.replies["task"] = [(200, task_record("failed", errorCode="boom", errorMessage="model error"))]
        task = await self.client.wait_for_task("sr_1", timeout_seconds=30)
        self.assertEqual(task["state"], "failed")
        failure = SparkRayTaskFailed(task)
        self.assertEqual((failure.task_id, failure.error_code, failure.settled), ("sr_1", "boom", True))
        self.assertIn("Final charge: $0.05", str(failure))

    async def test_a_rejected_submission_says_the_reservation_was_released(self):
        failure = SparkRayTaskFailed(task_record("failed", errorCode="submission_rejected"))
        self.assertIn("reservation was released", str(failure))

    async def test_a_timeout_carries_the_task_id(self):
        self.api.replies["task"] = [(200, task_record("running", settled=False))]
        with self.assertRaises(SparkRayWaitTimeout) as caught:
            await self.client.wait_for_task("sr_1", timeout_seconds=0.0001)
        self.assertEqual(caught.exception.task_id, "sr_1")
        self.assertIn("sr_1", str(caught.exception))
        self.assertIn("Task Result", str(caught.exception))
        self.assertFalse(caught.exception.transient)

    async def test_an_unknown_task_stops_the_wait(self):
        self.api.replies["task"] = [(404, v1_error("task not found", type="invalid_request_error", code="not_found"))]
        with self.assertRaises(SparkRayApiError) as caught:
            await self.client.wait_for_task("sr_x", timeout_seconds=30)
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(len(self.api.calls("task")), 1)


class ChatTest(ClientTestBase):
    async def test_a_paid_chat_request_is_never_resent(self):
        self.api.replies["chat"] = [(503, v1_error("busy", code="unavailable"))]
        with self.assertRaises(SparkRayApiError):
            await self.client.chat_completion({"model": "m", "messages": []}, idempotency_key="k")
        self.assertEqual(len(self.api.calls("chat")), 1)


@unittest.skipIf(web is None, "aiohttp is not installed")
class OutputTest(unittest.TestCase):
    def test_output_lists_are_found_under_the_usual_keys(self):
        self.assertEqual(output_assets({"output": {"images": ["https://x/a.png"]}})[0]["mime"], "image/png")
        self.assertEqual(output_assets({"output": {"videos": [{"url": "https://x/a.mp4"}]}})[0]["mime"], "video/mp4")
        self.assertEqual(output_assets({"output": {"assets": [{"key": "k/0.wav"}]}})[0]["key"], "k/0.wav")
        self.assertTrue(output_assets({"output": {"assets": [{"mime": "image/png"}]}})[0]["unavailable"])
        self.assertEqual(output_assets({"output": None}), [])

    def test_terminal_and_downloadable_are_separate(self):
        self.assertTrue(output_available(task_record("succeeded")))
        self.assertFalse(output_available(task_record("succeeded", contentState="purged")))
        self.assertFalse(output_available(task_record("succeeded", contentState="expired")))
        self.assertFalse(output_available(task_record("failed")))

    def test_default_wait_follows_the_deadline(self):
        self.assertEqual(default_wait_seconds({"deadlineAt": "2000-01-01T00:00:00.123456789Z"}), 60.0)
        self.assertGreater(default_wait_seconds({"deadlineAt": "2999-01-01T00:00:00Z"}), 3600)
        self.assertEqual(default_wait_seconds({}), 20 * 60 + 60)


@unittest.skipIf(web is None, "aiohttp is not installed")
class KeyCheckTest(unittest.TestCase):
    def test_only_an_invalid_key_is_refused(self):
        from sparkray_nodes.routes import _key_was_refused

        self.assertTrue(_key_was_refused(SparkRayApiError("bad key", status=401)))
        self.assertFalse(_key_was_refused(SparkRayApiError("no read_balance", status=403)))
        self.assertFalse(_key_was_refused(SparkRayApiError("server error", status=500)))


if __name__ == "__main__":
    unittest.main()
