"""The model list that the nodes are generated from.

ComfyUI defines node types once, at startup. Startup loads immediately from disk without blocking
on network I/O:

1. the cache from the last successful live fetch (``catalog-cache.json``);
2. the snapshot shipped with this package, so the nodes exist before a key is set.

When a key is configured and the cache is missing or stale beyond its TTL, a singleflight
background refresh updates ``catalog-cache.json`` lazily for the next start without stalling
ComfyUI startup.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import config

log = logging.getLogger("sparkray")

SNAPSHOT_PATH = Path(__file__).resolve().parent.parent / "data" / "catalog-snapshot.json"

# In-memory TTL cache for live catalogue fetches (isolated by sha256(base_url + ":" + api_key)).
LIVE_CACHE_TTL_SECONDS = 300.0
LIVE_CACHE_MAX_ENTRIES = 32
# Disk cache freshness window before scheduling a non-blocking background refresh on startup.
DISK_CACHE_TTL_SECONDS = 6 * 3600.0
ENV_CATALOG_TTL = "SPARKRAY_CATALOG_TTL_SECONDS"

_live_cache: dict[str, tuple[list[dict[str, Any]], float]] = {}
_inflight: dict[tuple[int, str], asyncio.Task[list[dict[str, Any]]]] = {}
_background_tasks: set[asyncio.Task[Any]] = set()

# Only what the nodes use; the full catalogue entry carries much more.
KEPT_FIELDS = (
    "model",
    "displayName",
    "familyDisplayName",
    "provider",
    "modality",
    "tasks",
    "inputSchema",
    "pricing",
    "startingPrice",
    "taskTimeoutSeconds",
    "policyTier",
    "enabled",
    "summary",
    "familyPageSlug",
)


def slim(items: list[dict[str, Any]], public: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep what the nodes use, plus the summary and page slug from the public catalogue."""
    kept: list[dict[str, Any]] = []
    for item in items:
        model_id = item.get("model")
        if not isinstance(model_id, str) or not isinstance(item.get("inputSchema"), dict):
            continue
        entry = {key: item[key] for key in KEPT_FIELDS if key in item}
        for key in ("summary", "familyPageSlug"):
            value = (public.get(model_id) or {}).get(key) or item.get(key)
            if value:
                entry[key] = value
        kept.append(entry)
    # The API lists models newest first; that order is kept for menus and the chat model list.
    return kept


def _cache_path() -> Path:
    return config.config_dir() / "catalog-cache.json"


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return None
    return data


def write_cache(items: list[dict[str, Any]], *, scope: str | None = None) -> None:
    directory = config.config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"fetchedAt": int(time.time()), "items": items}
    if scope:
        payload["scope"] = scope
    fd, temp_path = tempfile.mkstemp(prefix=".catalog-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(temp_path, _cache_path())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)
        raise


def cached_public_fields() -> dict[str, dict[str, Any]]:
    """Summaries and page slugs from the snapshot and the cache, for when the public list fails."""
    known: dict[str, dict[str, Any]] = {}
    for source in (_read_json(SNAPSHOT_PATH), _read_json(_cache_path())):
        for item in (source or {}).get("items") or []:
            if isinstance(item, dict) and item.get("model"):
                fields = {k: item[k] for k in ("summary", "familyPageSlug") if item.get(k)}
                known.setdefault(item["model"], {}).update(fields)
    return known


def _credential_scope_key(api_key: str, base_url: str | None = None) -> str:
    resolved = (base_url if base_url is not None else config.get_base_url()).rstrip("/")
    return hashlib.sha256(f"{resolved}:{api_key}".encode()).hexdigest()


def disk_cache_ttl_seconds() -> float:
    raw = os.environ.get(ENV_CATALOG_TTL, "").strip()
    if raw:
        try:
            value = float(raw)
            if value >= 0:
                return value
        except ValueError:
            pass
    return DISK_CACHE_TTL_SECONDS


def clear_cache() -> None:
    """Clear in-memory catalogue cache entries and in-flight trackers (useful for tests/teardown)."""
    _live_cache.clear()
    _inflight.clear()


def cancel_background_tasks() -> None:
    """Cancel any pending background catalogue refresh tasks."""
    for task in list(_background_tasks):
        if not task.done():
            task.cancel()
    _background_tasks.clear()


def _get_live_cached(scope: str, ttl_seconds: float, *, now: float | None = None) -> list[dict[str, Any]] | None:
    entry = _live_cache.get(scope)
    if entry is None:
        return None
    items, fetched_at = entry
    current = time.monotonic() if now is None else now
    if current - fetched_at >= ttl_seconds:
        _live_cache.pop(scope, None)
        return None
    return list(items)


def _put_live_cached(scope: str, items: list[dict[str, Any]], *, now: float | None = None) -> None:
    current = time.monotonic() if now is None else now
    _live_cache.pop(scope, None)
    while len(_live_cache) >= LIVE_CACHE_MAX_ENTRIES:
        oldest = next(iter(_live_cache))
        _live_cache.pop(oldest, None)
    _live_cache[scope] = (list(items), current)


async def _fetch_live_uncached(api_key: str, base_url: str) -> list[dict[str, Any]]:
    from .client import SparkRayClient

    async with SparkRayClient(api_key, base_url) as client:
        items = await client.list_models()
        public = await asyncio.to_thread(cached_public_fields)
        try:
            for entry in await client.public_catalog():
                if entry.get("model"):
                    fields = {k: entry[k] for k in ("summary", "familyPageSlug") if entry.get(k)}
                    public.setdefault(entry["model"], {}).update(fields)
        except Exception as error:  # summaries and links are decoration; never fail the load on them
            log.info("SparkRay: model summaries unavailable (%s)", error)
    return slim(items, public)


async def fetch_live(
    api_key: str,
    *,
    force: bool = False,
    ttl_seconds: float = LIVE_CACHE_TTL_SECONDS,
) -> list[dict[str, Any]]:
    """Fetch the authenticated catalogue with TTL caching and singleflight deduplication.

    Cache keys are scoped by ``sha256(base_url + ":" + api_key)`` so different credentials never
    share model lists. Failed fetches are never cached.
    """
    base_url = config.get_base_url()
    scope = _credential_scope_key(api_key, base_url)
    if not force:
        cached = _get_live_cached(scope, ttl_seconds)
        if cached is not None:
            return cached

    loop = asyncio.get_running_loop()
    flight_key = (id(loop), scope)
    pending = _inflight.get(flight_key)
    if pending is None or pending.done():
        async def _run() -> list[dict[str, Any]]:
            items = await _fetch_live_uncached(api_key, base_url)
            if items:
                _put_live_cached(scope, items)
            return items

        pending = asyncio.create_task(_run())
        _inflight[flight_key] = pending

    try:
        return list(await asyncio.shield(pending))
    finally:
        if _inflight.get(flight_key) is pending and pending.done():
            _inflight.pop(flight_key, None)


def schedule_background_refresh(
    api_key: str,
    *,
    on_updated: Callable[[list[dict[str, Any]], int], None] | None = None,
) -> asyncio.Task[list[dict[str, Any]] | None]:
    """Lazily refresh the live catalogue in the background without blocking startup."""
    async def _refresh() -> list[dict[str, Any]] | None:
        try:
            items = await fetch_live(api_key)
            if items:
                fetched_at = int(time.time())
                scope = _credential_scope_key(api_key)
                try:
                    await asyncio.to_thread(write_cache, items, scope=scope)
                except OSError as error:
                    log.warning("SparkRay: could not write the catalogue cache: %s", error)
                if on_updated is not None:
                    on_updated(items, fetched_at)
                return items
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning("SparkRay: background model list refresh failed (%s)", error)
        return None

    task = asyncio.create_task(_refresh())
    _background_tasks.add(task)

    def _done(finished: asyncio.Task[Any]) -> None:
        _background_tasks.discard(finished)
        if not finished.cancelled():
            with contextlib.suppress(Exception):
                finished.exception()

    task.add_done_callback(_done)
    return task


async def load(
    *,
    allow_live: bool = True,
    blocking: bool = False,
    on_background_updated: Callable[[list[dict[str, Any]], int], None] | None = None,
) -> tuple[list[dict[str, Any]], str, int | None]:
    """Return ``(items, source, fetchedAt)``. Source is live, cache, snapshot or empty.

    By default (``blocking=False``), startup never waits on network I/O: it loads immediately from
    memory, ``catalog-cache.json``, or the bundled snapshot, and schedules a singleflight
    background refresh when a key is configured and the cache is missing, belongs to a different
    credential scope, or is past its TTL.
    """
    api_key, _ = config.get_api_key()
    current_scope = _credential_scope_key(api_key) if api_key else ""
    if api_key and allow_live and blocking:
        try:
            items = await fetch_live(api_key)
            if items:
                fetched_at = int(time.time())
                try:
                    await asyncio.to_thread(write_cache, items, scope=current_scope)
                except OSError as error:
                    log.warning("SparkRay: could not write the catalogue cache: %s", error)
                return items, "live", fetched_at
        except Exception as error:
            log.warning("SparkRay: could not load the live model list, using a saved copy (%s)", error)

    cached = await asyncio.to_thread(_read_json, _cache_path())
    disk_ttl = disk_cache_ttl_seconds()
    now = time.time()
    if cached and cached["items"]:
        fetched_at = cached.get("fetchedAt")
        cached_scope = cached.get("scope")
        same_scope = not current_scope or not cached_scope or cached_scope == current_scope
        fresh = same_scope and isinstance(fetched_at, (int, float)) and (now - float(fetched_at)) < disk_ttl
        if api_key and allow_live and not fresh:
            schedule_background_refresh(api_key, on_updated=on_background_updated)
        return cached["items"], "cache", fetched_at

    snapshot = await asyncio.to_thread(_read_json, SNAPSHOT_PATH)
    if api_key and allow_live:
        schedule_background_refresh(api_key, on_updated=on_background_updated)
    if snapshot and snapshot["items"]:
        return snapshot["items"], "snapshot", snapshot.get("fetchedAt")
    return [], "empty", None
