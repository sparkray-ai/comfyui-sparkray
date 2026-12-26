"""Regression tests for Wave 2B polling/retry/jitter, shared session, to_thread, streaming, and lazy catalog."""

import asyncio
import email.utils
import gc
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

try:
    from aiohttp import web
except ImportError:  # pragma: no cover
    web = None

if web is not None:
    from tests import comfy_stub

    comfy_stub.install()
    from sparkray_nodes import catalog, config, extension, nodes
    from sparkray_nodes import client as client_module
    from sparkray_nodes import routes as routes_module
    from sparkray_nodes.client import (
        SHARED_CONNECTOR_LIMIT,
        SHARED_CONNECTOR_LIMIT_PER_HOST,
        SparkRayApiError,
        SparkRayClient,
        SparkRayWaitTimeout,
        _parse_poll_after_seconds,
        _parse_retry_after,
        _poll_delay,
        _retry_after_delay,
        close_shared_session,
        get_shared_session,
        pin_shared_session,
    )
    from sparkray_nodes.fields import FieldSpec, OutputPlan
    from tests.fake_api import FAKE_KEY, FakeApi, envelope, task_record, v1_error
    from tests.test_client import fast_timing


SAMPLE_MODEL = {
    "model": "acme/demo/text-to-image",
    "displayName": "Demo",
    "modality": "image",
    "tasks": ["text-to-image"],
    "inputSchema": {"type": "object", "properties": {"prompt": {"type": "string"}}, "required": ["prompt"]},
}


@unittest.skipIf(web is None, "aiohttp is not installed")
class PollingAndRetryE01Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.api = FakeApi()
        self.base = await self.api.start()
        self.client = SparkRayClient(FAKE_KEY, self.base)

    async def asyncTearDown(self):
        await self.client.close()
        await self.api.stop()

    def test_retry_after_parses_seconds_and_http_date_with_positive_jitter(self):
        now = 1_766_707_200.0  # 2025-12-26T00:00:00Z
        future = email.utils.formatdate(now + 45.0, usegmt=True)
        self.assertEqual(_parse_retry_after("120", now=now), 120.0)
        self.assertEqual(_parse_retry_after("2.5", now=now), 2.5)
        self.assertAlmostEqual(_parse_retry_after(future, now=now), 45.0, delta=1.0)
        self.assertIsNone(_parse_retry_after("invalid", now=now))

        self.assertEqual(_retry_after_delay(0.0), 0.0)
        with mock.patch.object(client_module.random, "random", return_value=0.0):
            self.assertEqual(_retry_after_delay(10.0), 10.0)
        with mock.patch.object(client_module.random, "random", return_value=0.5):
            self.assertAlmostEqual(_retry_after_delay(10.0), 11.0)
        with mock.patch.object(client_module.random, "random", return_value=1.0):
            self.assertAlmostEqual(_retry_after_delay(10.0), 12.0)

    def test_progressive_poll_cap_jitter_and_custom_interval(self):
        # random() == 0.5 -> multiplier 1.0 gives exact base.
        with mock.patch.object(client_module.random, "random", return_value=0.5):
            # Snappy first 15 s (<= 5 s).
            self.assertAlmostEqual(_poll_delay(0, 0.0), 2.0)
            self.assertAlmostEqual(_poll_delay(1, 2.0), 3.0)
            self.assertAlmostEqual(_poll_delay(2, 5.0), 4.5)
            self.assertAlmostEqual(_poll_delay(3, 9.5), 5.0)
            # 15-60 s steps up to 12 s.
            self.assertAlmostEqual(_poll_delay(6, 25.0), 12.0)
            # 60 s+ caps at 20 s.
            self.assertAlmostEqual(_poll_delay(10, 75.0), 20.0)
            # Custom interval honored even after 60 s.
            self.assertAlmostEqual(_poll_delay(8, 90.0, poll_interval=0.75), 0.75)
            self.assertAlmostEqual(_poll_delay(8, 90.0, poll_interval=1.0, max_poll_interval=4.0), 4.0)

        # Jitter is applied AFTER capping so the cap never flattens jitter.
        with mock.patch.object(client_module.random, "random", return_value=0.0):
            self.assertAlmostEqual(_poll_delay(10, 75.0), 15.0)
        with mock.patch.object(client_module.random, "random", return_value=1.0):
            self.assertAlmostEqual(_poll_delay(10, 75.0), 25.0)

        self.assertEqual(_parse_poll_after_seconds({"X-SparkRay-Poll-After-Ms": "7500"}), 7.5)
        self.assertEqual(_parse_poll_after_seconds({"x-sparkray-poll-after-ms": "9999999"}), 120.0)
        self.assertIsNone(_parse_poll_after_seconds({"X-SparkRay-Poll-After-Ms": "0"}))
        self.assertIsNone(_parse_poll_after_seconds({"X-SparkRay-Poll-After-Ms": "nope"}))

    async def test_wait_disables_inner_get_task_retries_and_honors_retry_after_and_hint(self):
        sleeps: list[float] = []

        async def fake_sleep(seconds: float, _check) -> None:
            sleeps.append(seconds)

        future_date = email.utils.formatdate(time.time() + 40.0, usegmt=True)
        self.api.replies["task"] = [
            (200, task_record("running", settled=False), {"X-SparkRay-Poll-After-Ms": "8000"}),
            (429, v1_error("rate limited", code="rate_limit_exceeded"), {"Retry-After": "90"}),
            (503, v1_error("unavailable", code="unavailable"), {"Retry-After": future_date}),
            (200, task_record("succeeded")),
        ]
        with (
            mock.patch.object(client_module, "interruptible_sleep", side_effect=fake_sleep),
            mock.patch.object(client_module.random, "random", return_value=0.5),
        ):
            task = await self.client.wait_for_task("sr_1", timeout_seconds=300.0)

        self.assertEqual(task["state"], "succeeded")
        # Strictly 4 polls total: zero 3x inner retry amplification on 429 or 503!
        self.assertEqual(len(self.api.calls("task")), 4)
        # 1st sleep honors X-SparkRay-Poll-After-Ms: 8.0s * (1 + 0.5 * 0.15) = 8.6s.
        self.assertAlmostEqual(sleeps[0], 8.6, places=2)
        # 2nd sleep honors Retry-After: 90s * 1.10 = 99.0s (never collapsed to 5s!).
        self.assertAlmostEqual(sleeps[1], 99.0, places=2)
        # 3rd sleep honors HTTP-Date Retry-After (~40s * 1.10 = ~44s).
        self.assertGreaterEqual(sleeps[2], 38.0)
        self.assertLessEqual(sleeps[2], 50.0)

    async def test_wait_raises_timeout_instead_of_violating_long_retry_after(self):
        sleeps: list[float] = []

        async def fake_sleep(seconds: float, _check) -> None:
            sleeps.append(seconds)

        self.api.replies["task"] = [
            (429, v1_error("rate limited", code="rate_limit_exceeded"), {"Retry-After": "120"}),
        ]
        with (
            mock.patch.object(client_module, "interruptible_sleep", side_effect=fake_sleep),
            self.assertRaises(SparkRayWaitTimeout),
        ):
            await self.client.wait_for_task("sr_1", timeout_seconds=30.0)
        self.assertEqual(len(self.api.calls("task")), 1)
        self.assertEqual(sleeps, [])

    async def test_wait_honors_custom_poll_interval_over_poll_after_hint_while_obeying_retry_after(self):
        sleeps: list[float] = []

        async def fake_sleep(seconds: float, _check) -> None:
            sleeps.append(seconds)

        self.api.replies["task"] = [
            (200, task_record("running", settled=False), {"X-SparkRay-Poll-After-Ms": "15000"}),
            (429, v1_error("rate limited", code="rate_limit_exceeded"), {"Retry-After": "10"}),
            (200, task_record("succeeded")),
        ]
        with (
            mock.patch.object(client_module, "interruptible_sleep", side_effect=fake_sleep),
            mock.patch.object(client_module.random, "random", return_value=0.5),
        ):
            task = await self.client.wait_for_task("sr_1", timeout_seconds=60.0, poll_interval=0.4)
        self.assertEqual(task["state"], "succeeded")
        self.assertEqual(len(self.api.calls("task")), 3)
        # Explicit caller poll_interval (0.4 s) beats X-SparkRay-Poll-After-Ms (15 s).
        self.assertAlmostEqual(sleeps[0], 0.4, places=2)
        # 429 Retry-After (10 s + 10% jitter) is still strictly obeyed.
        self.assertAlmostEqual(sleeps[1], 11.0, places=2)

    async def test_wait_retries_html_gateway_502_503_with_retry_after_and_clamps_huge_headers(self):
        sleeps: list[float] = []

        async def fake_sleep(seconds: float, _check) -> None:
            sleeps.append(seconds)

        self.api.replies["task"] = [
            (502, "<html><body>502 Bad Gateway</body></html>"),
            (503, "<html><body>503 Overloaded</body></html>", {"Retry-After": "12"}),
            (200, task_record("succeeded")),
        ]
        with (
            mock.patch.object(client_module, "interruptible_sleep", side_effect=fake_sleep),
            mock.patch.object(client_module.random, "random", return_value=0.5),
        ):
            task = await self.client.wait_for_task("sr_1", timeout_seconds=120.0)
        self.assertEqual(task["state"], "succeeded")
        self.assertEqual(len(self.api.calls("task")), 3)
        self.assertAlmostEqual(sleeps[0], 2.0, places=2)
        self.assertAlmostEqual(sleeps[1], 13.2, places=2)

        huge = "9" * 400
        self.assertEqual(_parse_retry_after(huge), 86_400.0)
        self.assertEqual(_parse_poll_after_seconds({"X-SparkRay-Poll-After-Ms": huge}), 120.0)
        with mock.patch.object(client_module.random, "random", return_value=0.0):
            self.assertEqual(_retry_after_delay(float("inf")), 86_400.0)


@unittest.skipIf(web is None, "aiohttp is not installed")
class SharedSessionE04Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.api = FakeApi()
        self.base = await self.api.start()

    async def asyncTearDown(self):
        await self.api.stop()

    async def test_clients_reuse_shared_bounded_session_across_executions(self):
        self.api.replies["balance"] = [(200, envelope({"available": "5.00"}))]
        pin_shared_session()
        sessions = []
        async with SparkRayClient(FAKE_KEY, self.base) as c1:
            await c1.balance()
            sessions.append(c1._session_or_new())
        # On a pinned long-lived server loop, exiting async with keeps the shared session warm.
        self.assertFalse(sessions[0].closed)

        async with SparkRayClient("sk-sr-other_1111", self.base) as c2:
            await c2.balance()
            sessions.append(c2._session_or_new())

        self.assertIs(sessions[0], sessions[1])
        self.assertIs(sessions[0], get_shared_session())
        self.assertEqual(sessions[0].connector.limit, SHARED_CONNECTOR_LIMIT)
        self.assertEqual(sessions[0].connector.limit_per_host, SHARED_CONNECTOR_LIMIT_PER_HOST)

        # Clean teardown unpins and closes it, and the next call lazily creates a fresh open session.
        await close_shared_session()
        self.assertTrue(sessions[0].closed)
        fresh = get_shared_session()
        self.assertIsNot(fresh, sessions[0])
        self.assertFalse(fresh.closed)
        await close_shared_session()


@unittest.skipIf(web is None, "aiohttp is not installed")
class EphemeralLoopSessionE04Test(unittest.TestCase):
    def test_repeated_asyncio_run_never_leaks_shared_sessions_or_loops(self):
        # Ensure clean slate before running multiple ephemeral asyncio.run() loops.
        self.assertEqual(len(client_module._shared_sessions), 0)
        seen_sessions = []

        async def run_ephemeral_prompt():
            api = FakeApi()
            base = await api.start()
            api.replies["balance"] = [(200, envelope({"available": "1.00"}))]
            try:
                async with SparkRayClient(FAKE_KEY, base) as c1, SparkRayClient("sk-sr-b_2222", base) as c2:
                    await asyncio.gather(c1.balance(), c2.balance())
                    s1 = c1._session_or_new()
                    s2 = c2._session_or_new()
                    self.assertIs(s1, s2, "concurrent clients on same loop must share one session")
                    seen_sessions.append(s1)
                # Once the last client on an unpinned ephemeral loop exits, the session closes immediately!
                self.assertTrue(seen_sessions[-1].closed)
                self.assertEqual(len(client_module._shared_sessions), 0)
            finally:
                await api.stop()

        for _ in range(5):
            asyncio.run(run_ephemeral_prompt())

        self.assertEqual(len(seen_sessions), 5)
        self.assertTrue(all(s.closed for s in seen_sessions))
        self.assertEqual(len(client_module._shared_sessions), 0)


@unittest.skipIf(web is None, "aiohttp is not installed")
class StreamingAndOffloadE04Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fast_timing(self)
        self.api = FakeApi()
        self.base = await self.api.start()
        self.client = SparkRayClient(FAKE_KEY, self.base)

    async def asyncTearDown(self):
        await self.client.close()
        await self.api.stop()

    async def test_download_to_file_streams_in_bounded_chunks_and_enforces_limit(self):
        payload = b"0123456789abcdef" * (64 * 1024)  # 1 MiB
        self.api.replies["file"] = [(200, payload, {"Content-Type": "video/mp4"})]
        signed = f"{self.base}/files/out.png?sig=secret-stream-token"

        writes: list[int] = []
        real_write = os.fdopen

        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(client_module, "DOWNLOAD_CHUNK_BYTES", 32 * 1024):
                # Track that individual writes stay bounded instead of writing one giant buffer.
                def tracking_fdopen(fd, mode):
                    handle = real_write(fd, mode)
                    orig_write = handle.write

                    def wrapped_write(chunk):
                        writes.append(len(chunk))
                        return orig_write(chunk)

                    handle.write = wrapped_write
                    return handle

                with mock.patch.object(client_module.os, "fdopen", side_effect=tracking_fdopen):
                    path, content_type = await self.client.download_to_file(signed, suffix=".mp4", directory=tmpdir)

            self.assertEqual(content_type, "video/mp4")
            self.assertEqual(path.read_bytes(), payload)
            self.assertGreater(len(writes), 4, "payload should stream across multiple chunks")
            self.assertLessEqual(max(writes), 32 * 1024)

            # Enforce max_bytes mid-stream and clean up the partial file without leaking URL.
            self.api.replies["file"] = [(200, payload, {"Content-Type": "video/mp4"})]
            before_files = set(os.listdir(tmpdir))
            with self.assertRaises(SparkRayApiError) as caught:
                await self.client.download_to_file(signed, max_bytes=1024, directory=tmpdir)
            self.assertNotIn("secret-stream-token", str(caught.exception))
            self.assertEqual(set(os.listdir(tmpdir)), before_files, "partial temp file must be removed on error")

    async def test_encode_and_decode_offload_to_worker_thread_and_stream_to_disk(self):
        main_thread = threading.get_ident()
        encode_threads: list[int] = []
        decode_threads: list[int] = []
        decode_sources: list[object] = []
        ticks = 0

        async def ticker():
            nonlocal ticks
            for _ in range(5):
                await asyncio.sleep(0.01)
                ticks += 1

        def slow_encode_video(_raw):
            encode_threads.append(threading.get_ident())
            time.sleep(0.05)
            return b"FAKE-MP4-BYTES", "video/mp4"

        def slow_decode_video(source):
            decode_threads.append(threading.get_ident())
            decode_sources.append(source)
            time.sleep(0.05)
            return ("video_handle", str(source))

        def slow_decode_images(sources):
            decode_threads.append(threading.get_ident())
            decode_sources.append(list(sources))
            return ("img_tensor", "alpha_tensor")

        self.api.replies["ticket"] = [
            (
                200,
                envelope(
                    {
                        "fileId": "fil_v",
                        "uploadUrl": f"{self.base}/storage/object",
                        "method": "PUT",
                        "headers": {"Content-Type": "video/mp4"},
                        "maxBytes": 1024 * 1024,
                    }
                ),
            )
        ]
        self.api.replies["put"] = [(200, "")]
        self.api.replies["commit"] = [(200, envelope({"uri": "sparkray://f/fil_v", "status": "ready"}))]
        self.api.replies["file"] = [(200, b"STREAMED-VIDEO-BYTES", {"Content-Type": "video/mp4"})]

        with (
            mock.patch.object(nodes.media, "encode_video", slow_encode_video, create=True),
            mock.patch.object(nodes.media, "decode_video", slow_decode_video, create=True),
            mock.patch.object(nodes.media, "decode_images", slow_decode_images, create=True),
        ):
            tick_task = asyncio.create_task(ticker())
            uri = await nodes._field_value(self.client, FieldSpec("video_url", "video"), object())
            self.assertEqual(uri, "sparkray://f/fil_v")

            video_task = task_record(
                "succeeded",
                output={"assets": [{"url": f"{self.base}/files/out.png", "mime": "video/mp4"}]},
            )
            outputs = await nodes._collect_outputs(self.client, OutputPlan("video"), video_task)
            await tick_task

            self.assertGreater(ticks, 0, "event loop must stay responsive while encoding/decoding off-thread")
            self.assertEqual(len(encode_threads), 1)
            self.assertNotEqual(encode_threads[0], main_thread)
            self.assertEqual(len(decode_threads), 1)
            self.assertNotEqual(decode_threads[0], main_thread)
            self.assertIsInstance(decode_sources[0], Path, "video decode should receive streamed Path, not RAM bytes")
            self.assertTrue(decode_sources[0].exists(), "video temp file stays on disk for downstream VideoFromFile")
            self.assertEqual(outputs[1], "sr_1")

            # Image temp files are unlinked after decode_images completes.
            self.api.replies["file"] = [(200, b"PNGDATA", {"Content-Type": "image/png"})]
            img_task = task_record(
                "succeeded",
                output={"assets": [{"url": f"{self.base}/files/out.png", "mime": "image/png"}]},
            )
            await nodes._collect_outputs(self.client, OutputPlan("image"), img_task)
            img_paths = decode_sources[1]
            self.assertEqual(len(img_paths), 1)
            self.assertIsInstance(img_paths[0], Path)
            self.assertFalse(img_paths[0].exists(), "image temp file must be unlinked after decode")

    async def test_live_video_temp_file_survives_age_cleanup_until_gc_and_orphans_are_swept(self):
        class FakeVideoFromFile:
            def __init__(self, path: str) -> None:
                self.path = Path(path)

        with tempfile.TemporaryDirectory() as tmpdir:
            self.api.replies["file"] = [(200, b"STREAMED-VIDEO-BYTES", {"Content-Type": "video/mp4"})]
            video_task = task_record(
                "succeeded",
                output={"assets": [{"url": f"{self.base}/files/out.png", "mime": "video/mp4"}]},
            )
            with (
                mock.patch.object(nodes.tempfile, "gettempdir", return_value=tmpdir),
                mock.patch.object(nodes.media, "decode_video", lambda src: FakeVideoFromFile(str(src)), create=True),
            ):
                video_obj, _ = await nodes._collect_outputs(self.client, OutputPlan("video"), video_task)
                video_path = video_obj.path
                self.assertTrue(video_path.exists())

                # Backdate live video file > 12 hours AND drop an orphaned file from a dead PID > 12 hours old.
                stale_time = time.time() - (12 * 3600)
                os.utime(video_path, (stale_time, stale_time))
                orphan = video_path.parent / "sparkray-pid999999-orphan.mp4"
                orphan.write_bytes(b"old-orphan")
                os.utime(orphan, (stale_time, stale_time))

                # Trigger cleanup via _video_temp_dir(): orphan is removed, live video MUST stay!
                nodes._video_temp_dir()
                self.assertFalse(orphan.exists(), "stale orphan from dead PID should be cleaned up")
                self.assertTrue(video_path.exists(), "live VideoFromFile path must NEVER be deleted while referenced")

                # Once VideoFromFile is garbage collected, weakref.finalize cleans up its temp file.
                del video_obj
                await asyncio.sleep(0)
                gc.collect()
                self.assertFalse(video_path.exists(), "released VideoFromFile temp file should be unlinked on GC")

    async def test_duplicate_concurrent_uploads_dedup_via_singleflight_and_partial_download_cleans_up(self):
        nodes._upload_cache.clear()
        nodes._upload_inflight.clear()
        self.api.replies["ticket"] = [
            (
                200,
                envelope(
                    {
                        "fileId": "fil_dup",
                        "uploadUrl": f"{self.base}/storage/object",
                        "method": "PUT",
                        "headers": {"Content-Type": "image/png"},
                        "maxBytes": 1024 * 1024,
                    }
                ),
            )
        ]
        self.api.replies["put"] = [(200, "")]
        self.api.replies["commit"] = [(200, envelope({"uri": "sparkray://f/fil_dup", "status": "ready"}))]

        def slow_encode(_item):
            time.sleep(0.01)
            return b"IDENTICAL-PNG-BYTES", "image/png"

        uris = await nodes._encode_and_upload_many(self.client, [1, 2, 3, 4], slow_encode)
        self.assertEqual(uris, ["sparkray://f/fil_dup"] * 4)
        self.assertEqual(len(self.api.calls("ticket")), 1, "4 identical concurrent uploads must deduplicate to 1")

        # Partial failure in multi-file download cleans up already-downloaded sibling temp files.
        self.api.replies["file"] = [
            (200, b"IMG-1", {"Content-Type": "image/png"}),
            (403, "denied"),
        ]
        assets = [
            {"url": f"{self.base}/files/out.png", "mime": "image/png"},
            {"url": f"{self.base}/files/out.png", "mime": "image/png"},
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(SparkRayApiError):
                await nodes._download_all_to_files(self.client, "sr_1", assets, "image/", directory=Path(tmpdir))
            remaining = os.listdir(tmpdir)
            self.assertEqual(remaining, [], "sibling temp files must be removed when one download fails")


@unittest.skipIf(web is None, "aiohttp is not installed")
class LazyCatalogCacheE04Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fast_timing(self)
        catalog.clear_cache()
        catalog.cancel_background_tasks()
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.api = FakeApi()
        self.base = await self.api.start()
        self.env = mock.patch.dict(
            os.environ,
            {
                config.ENV_API_KEY: FAKE_KEY,
                config.ENV_BASE_URL: self.base,
                config.ENV_CONFIG_DIR: self.home.name,
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    async def asyncTearDown(self):
        catalog.cancel_background_tasks()
        catalog.clear_cache()
        await self.api.stop()

    async def test_startup_catalog_load_never_blocks_on_slow_live_fetch(self):
        gate = asyncio.Event()

        async def slow_fetch(_api_key, _base_url):
            await gate.wait()
            return [SAMPLE_MODEL]

        with mock.patch.object(catalog, "_fetch_live_uncached", side_effect=slow_fetch):
            started = time.monotonic()
            items, source, _ = await catalog.load()
            elapsed = time.monotonic() - started

            self.assertEqual(source, "snapshot")
            self.assertGreater(len(items), 0)
            self.assertLess(elapsed, 0.5, "startup catalog.load() must return immediately without blocking on API")

            # Extension.get_node_list also returns immediately without hanging.
            ext = extension.SparkRayExtension()
            ext_started = time.monotonic()
            built = await ext.get_node_list()
            self.assertGreater(len(built), 5)
            self.assertLess(time.monotonic() - ext_started, 1.0)

            # Release background fetch and verify catalog-cache.json is populated lazily.
            gate.set()
            await asyncio.gather(*list(catalog._background_tasks))

        cached = json.loads((Path(self.home.name) / "catalog-cache.json").read_text())
        self.assertEqual([m["model"] for m in cached["items"]], ["acme/demo/text-to-image"])

        # Subsequent startup sees fresh disk cache (same scope) and performs zero network calls.
        with mock.patch.object(catalog, "_fetch_live_uncached", side_effect=AssertionError("should not fetch")):
            items2, source2, _ = await catalog.load()
        self.assertEqual(source2, "cache")
        self.assertEqual([m["model"] for m in items2], ["acme/demo/text-to-image"])

        # Switching API key invalidates disk cache scope and schedules background refresh immediately.
        refreshed_calls: list[str] = []

        async def fetch_for_new_key(api_key, _base_url):
            refreshed_calls.append(api_key)
            return [{**SAMPLE_MODEL, "model": "acme/new-key/t2i"}]

        with (
            mock.patch.dict(os.environ, {config.ENV_API_KEY: "sk-sr-switched_9999"}),
            mock.patch.object(catalog, "_fetch_live_uncached", side_effect=fetch_for_new_key),
        ):
            _, source3, _ = await catalog.load()
            self.assertEqual(source3, "cache")
            await asyncio.gather(*list(catalog._background_tasks))
        self.assertEqual(refreshed_calls, ["sk-sr-switched_9999"])

    async def test_fetch_live_uses_singleflight_ttl_cache_and_credential_isolation(self):
        calls: list[str] = []

        async def tracked_fetch(api_key, _base_url):
            calls.append(api_key)
            await asyncio.sleep(0.03)
            return [{**SAMPLE_MODEL, "model": f"org/{api_key}/t2i"}]

        with mock.patch.object(catalog, "_fetch_live_uncached", side_effect=tracked_fetch):
            # 5 concurrent fetches for key A share 1 in-flight request.
            results_a = await asyncio.gather(*(catalog.fetch_live("key-A") for _ in range(5)))
            self.assertEqual(calls, ["key-A"])
            for res in results_a:
                self.assertEqual(res[0]["model"], "org/key-A/t2i")

            # Repeat call within TTL hits memory cache (0 new calls).
            cached_a = await catalog.fetch_live("key-A")
            self.assertEqual(cached_a[0]["model"], "org/key-A/t2i")
            self.assertEqual(calls, ["key-A"])

            # Different API key NEVER shares cached catalog!
            res_b = await catalog.fetch_live("key-B")
            self.assertEqual(res_b[0]["model"], "org/key-B/t2i")
            self.assertEqual(calls, ["key-A", "key-B"])

            # routes._refresh_catalog uses cached fetch_live cleanly.
            routes_module.STATE["models"] = set()
            refreshed = await routes_module._refresh_catalog("key-A")
            self.assertTrue(refreshed["refreshed"])
            self.assertEqual(refreshed["count"], 1)
            self.assertEqual(calls, ["key-A", "key-B"])

    async def test_failed_catalog_fetch_is_not_cached(self):
        attempts = 0

        async def flaky_fetch(_api_key, _base_url):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise SparkRayApiError("temporary failure", status=503)
            return [SAMPLE_MODEL]

        with mock.patch.object(catalog, "_fetch_live_uncached", side_effect=flaky_fetch):
            with self.assertRaises(SparkRayApiError):
                await catalog.fetch_live("key-flaky")
            recovered = await catalog.fetch_live("key-flaky")
        self.assertEqual(attempts, 2)
        self.assertEqual([m["model"] for m in recovered], ["acme/demo/text-to-image"])


if __name__ == "__main__":
    unittest.main()
