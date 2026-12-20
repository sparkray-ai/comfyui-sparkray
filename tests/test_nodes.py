"""The node module itself, imported against a stub of ComfyUI's V3 API (see comfy_stub.py).

This checks what the nodes declare and runs one text-output model node end to end against the
local fake API. It is not a substitute for running the nodes inside a real ComfyUI.
"""

import json
import os
import tempfile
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
    from sparkray_nodes import config, nodes, runner, spend
    from sparkray_nodes.fields import LORA_TOKEN_ENV, build_fields, lora_link, plan_outputs
    from tests.fake_api import ACCEPTED, FAKE_KEY, FakeApi, envelope, quote, task_record
    from tests.test_client import fast_timing

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT = ROOT / "data" / "catalog-snapshot.json"

TRANSCRIBE = {
    "model": "acme/listen/speech-to-text",
    "displayName": "Listen",
    "modality": "audio",
    "tasks": ["speech-to-text"],
    "inputSchema": {"type": "object", "properties": {"prompt": {"type": "string"}}, "required": ["prompt"]},
}


def registered_node_ids():
    items = json.loads(SNAPSHOT.read_text())["items"]
    built, _ = nodes.build_all(items)
    return {node.define_schema().kwargs["node_id"] for node in built}


@unittest.skipIf(web is None, "aiohttp is not installed")
class BuildTest(unittest.TestCase):
    def test_every_snapshot_model_becomes_a_node(self):
        items = json.loads(SNAPSHOT.read_text())["items"]
        built, badges = nodes.build_all(items)
        ids = [node.define_schema().kwargs["node_id"] for node in built]
        self.assertEqual(len(ids), len(set(ids)))
        for fixed in ("SparkRay_LoRA", "SparkRay_TaskResult", "SparkRay_Chat", "SparkRay_PromptEnhance"):
            self.assertIn(fixed, ids)
        media = [m for m in items if m.get("modality") != "text" and "chat" not in (m.get("tasks") or [])]
        self.assertEqual(len(ids), len([m for m in media if m.get("enabled") is not False]) + 5)
        self.assertIn("SparkRay_Character", ids)
        self.assertTrue(badges)

    def test_task_result_only_reads(self):
        schema = nodes.SparkRayTaskResult.define_schema().kwargs
        self.assertEqual([i.args[0] for i in schema["inputs"]], ["task_id"])
        self.assertIn("never charges", schema["description"])


@unittest.skipIf(web is None, "aiohttp is not installed")
class LoraLinkTest(unittest.TestCase):
    HUB = "https://huggingface.co/acme/lora/resolve/main/w.safetensors"

    def test_public_link_passes_without_a_token(self):
        self.assertEqual(lora_link(f"  {self.HUB} ", use_token=False, token="hf_test_0000"), (self.HUB, ""))
        self.assertEqual(lora_link("https://example.com/w.safetensors", use_token=False, token="")[1], "")

    def test_a_repository_name_is_not_a_link(self):
        for value in ("acme/lora", "huggingface.co/acme/lora", "ftp://example.com/w.safetensors"):
            with self.subTest(value=value), self.assertRaises(ValueError) as caught:
                lora_link(value, use_token=False, token="")
            self.assertIn("direct public http(s) link", str(caught.exception))

    def test_a_token_is_only_for_huggingface_co(self):
        self.assertEqual(lora_link(self.HUB, use_token=True, token="hf_test_0000"), (self.HUB, "hf_test_0000"))
        with self.assertRaises(ValueError) as caught:
            lora_link("https://example.com/w.safetensors", use_token=True, token="hf_test_0000")
        self.assertIn("accepted only for huggingface.co links", str(caught.exception))
        self.assertIn("example.com", str(caught.exception))

    def test_a_missing_token_says_where_to_set_it(self):
        with self.assertRaises(ValueError) as caught:
            lora_link(self.HUB, use_token=True, token="")
        self.assertIn(LORA_TOKEN_ENV, str(caught.exception))


@unittest.skipIf(web is None, "aiohttp is not installed")
class NodeRunTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fast_timing(self)
        runner._attempts.clear()
        self.addCleanup(runner._attempts.clear)
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.api = FakeApi()
        base = await self.api.start()
        env = {
            config.ENV_API_KEY: FAKE_KEY,
            config.ENV_BASE_URL: base,
            config.ENV_CONFIG_DIR: self.home.name,
            config.ENV_MAX_COST: "0.10",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.specs = build_fields(TRANSCRIBE["inputSchema"])
        self.plan = plan_outputs(TRANSCRIBE)

    async def asyncTearDown(self):
        await self.api.stop()

    async def run_node(self):
        return await nodes.run_model(TRANSCRIBE, self.specs, self.plan, "12", {"prompt": "hello"})

    async def test_cast_reference_reaches_the_quoted_model_input(self):
        kai = {"id": "ent_kai", "kind": "character", "name": "Kai"}
        self.api.replies["characters"] = [
            (200, envelope({"items": [], "nextCursor": "two"})), (200, envelope({"items": [kai]})),
        ]
        self.api.replies["character"] = [(200, envelope({
            **kai, "assets": [{"kind": "audio", "id": "voice"}, {"kind": "image", "id": "ast_1"}],
            "voicePreviewUrl": "private",
        }))]
        result = await nodes.SparkRayCharacter.execute("Kai")
        self.assertEqual(result.values[0], "sparkray://a/ast_1")
        self.assertEqual(json.loads(result.values[1]), [result.values[0]])
        self.assertEqual(json.loads(result.values[2]), kai)
        self.assertEqual(self.api.calls("characters")[1]["query"]["cursor"], "two")
        self.assertEqual(self.api.calls("characters")[0]["query"]["kind"], "character")
        self.assertEqual(self.api.calls("character")[0]["match"]["id"], "ent_kai")
        self.assertFalse(self.api.calls("create"))
        self.api.replies["quote"] = [(200, quote("99999"))]
        spec = nodes.FieldSpec("image_url", "image", required=True)
        with self.assertRaises(spend.SpendBlocked):
            await nodes.run_model(TRANSCRIBE, [spec], self.plan, "12", {"cast_reference": result.values[0]})
        self.assertEqual(self.api.calls("quote")[0]["body"]["input"], {"image_url": result.values[0]})

    async def test_cast_rejects_ambiguous_names_and_missing_images(self):
        kai = {"id": "one", "kind": "character", "name": "Kai"}
        self.api.replies["characters"] = [(200, envelope({"items": [kai, {**kai, "id": "two"}]}))]
        with self.assertRaisesRegex(ValueError, "unique"):
            await nodes.SparkRayCharacter.execute("Kai")
        self.api.replies["character"] = [(200, envelope(kai))]
        with self.assertRaisesRegex(ValueError, "0 saved images"):
            await nodes.SparkRayCharacter.execute("one")

    async def test_prompt_enhancement_uses_the_offer_and_returns_the_rewrite(self):
        self.api.replies["offer"] = [(200, envelope({"available": True, "maxCostUsd": "0.007"}))]
        result = {"prompt": "Sunrise", "costUsd": "0.001", "taskId": "sr_1", "settled": True}
        self.api.replies["enhance"] = [(200, envelope(result))]
        output = await nodes.SparkRayPromptEnhance.execute("sun", "text-to-image", "expand", "anime")
        self.assertEqual(output.values, ("Sunrise", "0.001", "sr_1"))
        self.assertNotIn("Authorization", self.api.calls("offer")[0]["headers"])
        request = self.api.calls("enhance")[0]
        self.assertTrue(request["headers"]["Idempotency-Key"])
        self.assertEqual(request["headers"]["Authorization"], f"Bearer {FAKE_KEY}")
        self.assertEqual(request["body"], {
            "task": "text-to-image", "prompt": "sun", "approach": "expand", "look": "anime",
        })

    async def test_enhancement_blocks_missing_or_excessive_prices(self):
        for offer in [{"available": False}, {"available": True, "maxCostUsd": "0.11"}]:
            self.api.replies["offer"] = [(200, envelope(offer))]
            with self.assertRaises(spend.SpendBlocked):
                await nodes.SparkRayPromptEnhance.execute("sun", "text-to-image", "expand", "none")
        self.assertEqual(self.api.calls("enhance"), [])

    async def test_within_the_limit_the_node_returns_the_same_task(self):
        self.api.replies["quote"] = [(200, quote("0.05"))]
        self.api.replies["create"] = [ACCEPTED]
        self.api.replies["task"] = [(200, task_record("succeeded", output={"text": "hi there"}))]
        self.assertEqual(await self.run_node(), ["hi there", "sr_1"])
        self.assertEqual(self.api.calls("create")[0]["body"]["expectedCost"], "0.05")

    async def test_over_the_limit_the_node_stops_before_creating(self):
        self.api.replies["quote"] = [(200, quote("0.25"))]
        with self.assertRaises(spend.SpendBlocked) as caught:
            await self.run_node()
        self.assertEqual(caught.exception.reason, spend.OVER_LIMIT)
        self.assertIn("$0.25", str(caught.exception))
        self.assertEqual(self.api.calls("create"), [])

    async def test_without_a_limit_the_node_shows_the_price_and_stops(self):
        os.environ.pop(config.ENV_MAX_COST)
        self.api.replies["quote"] = [(200, quote("0.05"))]
        with self.assertRaises(spend.SpendBlocked) as caught:
            await self.run_node()
        self.assertEqual(caught.exception.reason, spend.NO_LIMIT)
        self.assertEqual(self.api.calls("create"), [])

    async def test_a_missing_key_says_how_to_set_it(self):
        os.environ.pop(config.ENV_API_KEY)
        with self.assertRaises(ValueError) as caught:
            await self.run_node()
        self.assertIn("SPARKRAY_API_KEY", str(caught.exception))
        self.assertIn("Settings > SparkRay", str(caught.exception))
        self.assertEqual(self.api.seen, [])

    async def test_lora_with_a_token_is_imported_and_the_token_is_not_kept(self):
        self.api.replies["import"] = [(200, envelope({"uri": "sparkray://f/fil_9", "status": "ready"}))]
        link = "https://huggingface.co/acme/lora/resolve/main/w.safetensors"
        with mock.patch.dict(os.environ, {LORA_TOKEN_ENV: "hf_test_0000"}):
            output = await nodes.SparkRayLoRA.execute(link, 0.8, None, True)
        self.assertEqual(output.values[0], [{"path": "sparkray://f/fil_9", "scale": 0.8}])
        self.assertEqual(self.api.calls("import")[0]["body"], {"url": link, "token": "hf_test_0000"})

    async def test_lora_without_a_token_passes_the_link_through(self):
        link = "https://huggingface.co/acme/lora/resolve/main/w.safetensors"
        output = await nodes.SparkRayLoRA.execute(link, 1.0, [{"path": "x", "scale": 1.0}])
        self.assertEqual(output.values[0][-1], {"path": link, "scale": 1.0})
        self.assertEqual(self.api.seen, [])

    async def test_task_result_reads_an_existing_task(self):
        self.api.replies["task"] = [(200, task_record("succeeded", output={"text": "done"}))]
        output = await nodes.SparkRayTaskResult.execute(" sr_1 ")
        images, video, audio, text, task_id = output.values
        self.assertEqual((text, task_id), ("done", "sr_1"))
        for blocked in (images, video, audio):
            self.assertIsInstance(blocked, comfy_stub.ExecutionBlocker)
        self.assertEqual({call["route"] for call in self.api.seen}, {"task"})


if __name__ == "__main__":
    unittest.main()
