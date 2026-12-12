"""The example workflows: valid, only known node types, no secrets, and the minimal one runs.

"Runs" means: its SparkRay node, with the widget values saved in the file, goes through the
real node code against the local fake API (ComfyUI itself is stubbed, see comfy_stub.py).
"""

import json
import os
import re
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
    from sparkray_nodes.fields import build_fields, plan_outputs
    from tests.fake_api import ACCEPTED, FAKE_KEY, FakeApi, quote, task_record
    from tests.test_client import fast_timing
    from tests.test_nodes import registered_node_ids

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = sorted((ROOT / "example_workflows").glob("*.json"))
SNAPSHOT = ROOT / "data" / "catalog-snapshot.json"
MINIMAL = ROOT / "example_workflows" / "text-to-image.json"
# Core ComfyUI nodes the examples may use next to the SparkRay ones.
CORE_NODES = {"LoadImage", "SaveImage", "SaveVideo", "SaveAudio", "PreviewAny"}
SECRETS = (
    re.compile(r"sk-sr-[A-Za-z0-9_]"),
    re.compile(r"hf_[A-Za-z0-9]{8,}"),
    re.compile(r"(?i)x-amz-(signature|credential)|[?&](sig|signature|token|expires|x-goog-signature)="),
    re.compile(r"sparkray://"),
)


def load(path):
    return json.loads(path.read_text())


@unittest.skipIf(web is None, "aiohttp is not installed")
class ExampleWorkflowTest(unittest.TestCase):
    def test_there_are_examples(self):
        self.assertIn(MINIMAL, WORKFLOWS)

    def test_every_example_is_valid_and_uses_only_known_nodes(self):
        known = registered_node_ids() | CORE_NODES
        for path in WORKFLOWS:
            with self.subTest(workflow=path.name):
                workflow = load(path)
                ids = {node["id"] for node in workflow["nodes"]}
                self.assertEqual(sorted({n["type"] for n in workflow["nodes"]} - known), [])
                for link in workflow["links"]:
                    self.assertIn(link[1], ids)
                    self.assertIn(link[3], ids)

    def test_the_secret_patterns_catch_samples(self):
        samples = (
            "sk-sr-test_0000",
            "hf_abcdefgh1234",
            "https://cdn.example.com/o.png?X-Amz-Signature=abc",
            "https://cdn.example.com/o.png?sig=abc",
            "sparkray://f/fil_1",
        )
        for pattern, sample in zip(SECRETS, (samples[0], samples[1], samples[2], samples[4]), strict=True):
            self.assertIsNotNone(pattern.search(sample))
        self.assertIsNotNone(SECRETS[2].search(samples[3]))

    def test_no_key_token_or_signed_url_is_saved(self):
        for path in WORKFLOWS:
            text = path.read_text()
            for pattern in SECRETS:
                with self.subTest(workflow=path.name, pattern=pattern.pattern):
                    self.assertIsNone(pattern.search(text))

    def test_the_minimal_example_is_one_model_node_into_save_image(self):
        types = [node["type"] for node in load(MINIMAL)["nodes"]]
        self.assertEqual(len([t for t in types if t.startswith("SparkRay_")]), 1)
        self.assertIn("SaveImage", types)


@unittest.skipIf(web is None, "aiohttp is not installed")
class MinimalExampleRunTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fast_timing(self)
        runner._attempts.clear()
        self.addCleanup(runner._attempts.clear)
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.api = FakeApi()
        env = {
            config.ENV_API_KEY: FAKE_KEY,
            config.ENV_BASE_URL: await self.api.start(),
            config.ENV_CONFIG_DIR: self.home.name,
            config.ENV_MAX_COST: "0.10",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.lines = []
        show = mock.patch.object(nodes, "_show", lambda _node, text: self.lines.append(text))
        show.start()
        self.addCleanup(show.stop)
        # Decoding the image needs torch; the request and the task are what is checked here.
        collect = mock.patch.object(nodes, "_collect_outputs", self.fake_collect)
        collect.start()
        self.addCleanup(collect.stop)

        node = next(n for n in load(MINIMAL)["nodes"] if n["type"].startswith("SparkRay_"))
        items = json.loads(SNAPSHOT.read_text())["items"]
        self.model = next(m for m in items if nodes.node_id_for(m["model"]) == node["type"])
        self.specs = build_fields(self.model["inputSchema"])
        names = {spec.name for spec in self.specs}
        self.values = {k: v for k, v in node["widgets_values_named"].items() if k in names}
        self.node_id = str(node["id"])

    async def asyncTearDown(self):
        await self.api.stop()

    async def fake_collect(self, _client, _plan, task):
        return ["<images>", task["taskId"]]

    async def run_example(self):
        return await nodes.run_model(self.model, self.specs, plan_outputs(self.model), self.node_id, self.values)

    async def test_quote_create_and_output_are_the_same_request_and_task(self):
        self.api.replies["quote"] = [(200, quote("0.05"))]
        self.api.replies["create"] = [ACCEPTED]
        self.api.replies["task"] = [(200, task_record("succeeded"))]
        self.assertEqual(await self.run_example(), ["<images>", "sr_1"])
        quoted = self.api.calls("quote")[0]["body"]
        created = self.api.calls("create")[0]["body"]
        self.assertEqual(quoted["model"], created["model"])
        self.assertEqual(quoted["input"], created["input"])
        self.assertEqual(created["input"]["prompt"], self.values["prompt"])
        self.assertEqual(created["expectedCost"], "0.05")
        self.assertTrue(any(line.startswith("Quoted $0.05, limit $0.10") for line in self.lines))
        self.assertTrue(self.lines[-1].endswith("Task sr_1"))
        self.assertIn("Charged $0.05", self.lines[-1])

    async def test_over_the_limit_the_example_stops_before_creating(self):
        self.api.replies["quote"] = [(200, quote("0.25"))]
        with self.assertRaises(spend.SpendBlocked) as caught:
            await self.run_example()
        self.assertIn("$0.25", str(caught.exception))
        self.assertIn("$0.10", str(caught.exception))
        self.assertEqual(self.api.calls("create"), [])


if __name__ == "__main__":
    unittest.main()
