"""A local fake of the SparkRay API for the client and runner tests. No network, no real keys.

Each test sets ``FakeApi.replies[route]`` to a list of replies, served in order (the last one
repeats). A reply is ``(status, body)`` or ``(status, body, headers)``; a body that is a ``str`` is
sent as is (not JSON). Every request is recorded in ``FakeApi.seen``.
"""

from __future__ import annotations

import json
import os
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer

FAKE_KEY = "sk-sr-test_0000"


def envelope(data: Any = None, *, code: int = 200, msg: str = "success", reason: str = "") -> dict[str, Any]:
    body: dict[str, Any] = {"code": code, "msg": msg, "request_id": "req_env"}
    if data is not None:
        body["data"] = data
    if reason:
        body["data"] = {"reason": reason}
    return body


def v1_error(message: str, *, type: str = "api_error", code: str = "task_creation_failed") -> dict[str, Any]:
    return {"error": {"message": message, "type": type, "code": code, "param": None}}


def quote(amount: Any = "0.05", **extra: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "serverTime": "2026-12-12T00:00:00Z",
        "model": "acme/model/text-to-image",
        "currency": "USD",
        "unit": "image",
        "quantity": "1",
        "priceType": "estimate",
    }
    if amount is not None:
        data["amountUsd"] = amount
        data["amount"] = amount
    data.update(extra)
    return envelope(data)


def task_record(state: str = "succeeded", **extra: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "taskId": "sr_1",
        "model": "acme/model/text-to-image",
        "state": state,
        "cost": "0.05",
        "settled": state != "queued" and state != "running",
        "createdAt": "2026-12-12T00:00:00Z",
        "deadlineAt": "2999-01-01T00:20:00Z",
        "contentState": "present",
        "retention": {
            "outputsExpireAt": "2999-01-01T00:00:00Z",
            "promptsExpireAt": "2999-01-01T00:00:00Z",
            "source": "platform",
        },
    }
    if state == "succeeded":
        record["output"] = {"assets": [{"key": "out/0.png", "mime": "image/png"}]}
    record.update(extra)
    return record


ACCEPTED = (
    202,
    {
        "taskId": "sr_1",
        "id": "sr_1",
        "model": "acme/model/text-to-image",
        "state": "queued",
        "estimatedCost": "0.050000000",
        "createdAt": "2026-12-12T00:00:00Z",
    },
)

ROUTES = (
    ("GET", "/api/v1/assets/entities", "characters"),
    ("GET", "/api/v1/assets/entities/{id}", "character"),
    ("GET", "/console/v1/catalog/prompt-enhance", "offer"),
    ("GET", "/console/v1/catalog/models", "public-catalog"),
    ("POST", "/api/v1/prompts/enhance", "enhance"),
    ("GET", "/api/v1/models", "models"),
    ("POST", "/api/v1/jobs/quote", "quote"),
    ("POST", "/v1/tasks", "create"),
    ("GET", "/v1/tasks/{task_id}", "task"),
    ("POST", "/api/v1/common/upload-url", "ticket"),
    ("PUT", "/storage/object", "put"),
    ("POST", "/api/v1/files/{file_id}/commit", "commit"),
    ("POST", "/api/v1/files/import", "import"),
    ("POST", "/api/v1/common/download-url", "download-url"),
    ("GET", "/files/out.png", "file"),
    ("POST", "/v1/chat/completions", "chat"),
    ("GET", "/api/v1/chat/credit", "balance"),
)


class FakeApi:
    def __init__(self) -> None:
        self.replies: dict[str, list[tuple]] = {}
        self.seen: list[dict[str, Any]] = []
        self.server: TestServer | None = None
        self.base = ""
        self._proxy_env: dict[str, str | None] = {}

    async def start(self) -> str:
        # The client honours HTTP(S)_PROXY like any aiohttp client; the fake server is local.
        for name in ("NO_PROXY", "no_proxy"):
            self._proxy_env[name] = os.environ.get(name)
            os.environ[name] = "127.0.0.1,localhost"
        app = web.Application()
        for method, path, name in ROUTES:
            app.router.add_route(method, path, self._handler(name))
        self.server = TestServer(app)
        await self.server.start_server()
        self.base = str(self.server.make_url("")).rstrip("/")
        return self.base

    async def stop(self) -> None:
        from sparkray_nodes.client import close_shared_session

        await close_shared_session()
        if self.server is not None:
            await self.server.close()
        for name, value in self._proxy_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def calls(self, name: str) -> list[dict[str, Any]]:
        return [call for call in self.seen if call["route"] == name]

    def _handler(self, name: str):
        async def handle(request: web.Request) -> web.StreamResponse:
            raw = await request.read()
            try:
                body = json.loads(raw) if raw and request.content_type == "application/json" else None
            except ValueError:
                body = None
            self.seen.append(
                {
                    "route": name,
                    "path": request.path,
                    "query": dict(request.query),
                    "headers": dict(request.headers),
                    "body": body,
                    "raw": raw,
                    "match": dict(request.match_info),
                }
            )
            queue = self.replies.get(name)
            if not queue:
                return web.json_response(v1_error("no reply scripted", code="not_found"), status=404)
            reply = queue.pop(0) if len(queue) > 1 else queue[0]
            if callable(reply):
                reply = reply(request, body)
            status, payload, *rest = reply
            headers = rest[0] if rest else {}
            if isinstance(payload, bytes):
                return web.Response(status=status, body=payload, headers=headers)
            if isinstance(payload, str):
                return web.Response(status=status, text=payload, headers=headers)
            return web.json_response(payload, status=status, headers=headers)

        return handle
