"""The ComfyUI V3 entry point."""

from __future__ import annotations

import logging

from comfy_api.latest import ComfyExtension, io

from . import VERSION, catalog, routes
from .client import pin_shared_session
from .nodes import build_all

log = logging.getLogger("sparkray")


class SparkRayExtension(ComfyExtension):
    async def on_load(self) -> None:
        pin_shared_session()
        routes.register()

    async def get_node_list(self) -> list[type[io.ComfyNode]]:
        # Startup reads only local cache/snapshot so ComfyUI never blocks on network I/O;
        # stale or missing caches refresh lazily in the background via singleflight.
        items, source, fetched_at = await catalog.load()
        nodes, badges = build_all(items)
        routes.STATE.update(
            source=source,
            count=len(nodes),
            fetchedAt=fetched_at,
            badges=badges,
            models={str(item.get("model")) for item in items},
        )
        log.info("SparkRay %s: %d nodes from the %s model list", VERSION, len(nodes), source)
        return nodes


async def comfy_entrypoint() -> SparkRayExtension:
    return SparkRayExtension()
