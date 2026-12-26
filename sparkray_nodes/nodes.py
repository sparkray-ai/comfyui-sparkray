"""ComfyUI node classes: one per media model, plus Chat and LoRA helpers."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import mimetypes
import os
import re
import tempfile
import threading
import time
import uuid
import weakref
from dataclasses import replace
from pathlib import Path
from typing import Any

from comfy_api.latest import io

from . import config, media, runner, spend
from .client import (
    SparkRayApiError,
    SparkRayClient,
    SparkRayTaskFailed,
    output_assets,
    output_available,
    output_text,
)
from .fields import (
    LORA_TOKEN_ENV,
    LORA_TOKEN_HOST,
    OMIT,
    RERUN_SEED,
    RERUN_SEED_TOOLTIP,
    FieldSpec,
    OutputPlan,
    build_fields,
    category_for,
    lora_link,
    model_page,
    needs_rerun_seed,
    node_id_for,
    plan_outputs,
    widget_to_value,
)
from .pricing import badge_for, describe_price

log = logging.getLogger("sparkray")

LORAS = io.Custom("SPARKRAY_LORAS")

NO_KEY_MESSAGE = (
    "No SparkRay key is set. Open Settings > SparkRay and paste a key from "
    "https://sparkray.ai/console/keys, or set the SPARKRAY_API_KEY environment variable, then run "
    "the workflow again."
)
UPLOAD_CACHE_SECONDS = 12 * 3600
UPLOAD_CACHE_MAX_SIZE = 512
UPLOAD_CONCURRENCY = 4
MAX_INPUT_FILE_BYTES = 512 * 1024 * 1024
VIDEO_TEMP_TTL_SECONDS = 6 * 3600
# Fast, inexpensive and able to read images; the first one still in the catalogue is preselected.
CHAT_DEFAULTS = ("google/gemini-3.7-flash/chat", "google/gemini-3-flash-preview/chat", "deepseek/v4.1-flash/chat")

# sha256 of the bytes, per credential scope + content_type -> (sparkray:// URI, uploaded at).
# Singleflight deduplicates concurrent uploads of identical bytes so retries stay idempotent.
_upload_cache: dict[tuple[str, str, str], tuple[str, float]] = {}
_upload_inflight: dict[tuple[int, str, str, str], asyncio.Task[str]] = {}

# Live VideoFromFile temp paths kept alive for the lifetime of the VideoFromFile object via
# weakref.finalize so age-based orphan sweeping never deletes an actively cached video.
_live_video_lock = threading.Lock()
_live_video_files: set[Path] = set()


def _interrupt_check() -> None:
    import comfy.model_management

    comfy.model_management.throw_exception_if_processing_interrupted()


def _show(node_id: str | None, text: str) -> None:
    if not node_id:
        return
    try:
        from server import PromptServer

        PromptServer.instance.send_progress_text(text, node_id)
    except Exception:  # the status line is a courtesy; never fail a run over it
        pass


async def _upload(client: SparkRayClient, data: bytes, content_type: str) -> str:
    account = hashlib.sha256(f"{client.base_url}:{client.api_key}".encode()).hexdigest()[:32]
    digest = hashlib.sha256(data).hexdigest()
    cache_key = (account, content_type, digest)
    now = time.time()
    cached = _upload_cache.get(cache_key)
    if cached and now - cached[1] < UPLOAD_CACHE_SECONDS:
        return cached[0]

    loop = asyncio.get_running_loop()
    flight_key = (id(loop), account, content_type, digest)
    pending = _upload_inflight.get(flight_key)
    if pending is None or pending.done():
        async def _do_upload() -> str:
            uri = await client.upload(data, content_type)
            ts = time.time()
            if len(_upload_cache) >= UPLOAD_CACHE_MAX_SIZE:
                expired = [k for k, (_, t) in _upload_cache.items() if ts - t >= UPLOAD_CACHE_SECONDS]
                for k in expired:
                    _upload_cache.pop(k, None)
                while len(_upload_cache) >= UPLOAD_CACHE_MAX_SIZE:
                    oldest = next(iter(_upload_cache))
                    _upload_cache.pop(oldest, None)
            _upload_cache[cache_key] = (uri, ts)
            return uri

        pending = asyncio.create_task(_do_upload())
        _upload_inflight[flight_key] = pending

    try:
        return await asyncio.shield(pending)
    finally:
        if _upload_inflight.get(flight_key) is pending and pending.done():
            _upload_inflight.pop(flight_key, None)


def _read_input_file(path: str) -> bytes:
    size = os.path.getsize(path)
    if size > MAX_INPUT_FILE_BYTES:
        raise ValueError(
            f"input file is {size} bytes, exceeding the local upload limit of {MAX_INPUT_FILE_BYTES} bytes"
        )
    with open(path, "rb") as handle:
        return handle.read()


def _video_file_prefix() -> str:
    return f"sparkray-pid{os.getpid()}-"


def _release_live_video(resolved: Path) -> None:
    with _live_video_lock:
        _live_video_files.discard(resolved)
    with contextlib.suppress(OSError):
        resolved.unlink()


def _mark_live_video(path: Path) -> Path:
    resolved = path.resolve()
    with _live_video_lock:
        _live_video_files.add(resolved)
    return resolved


def _bind_live_video(video: Any, path: Path) -> Any:
    """Bind temp video file cleanup to the lifetime of ``video`` via weakref.finalize."""
    resolved = _mark_live_video(path)
    with contextlib.suppress(TypeError):
        weakref.finalize(video, _release_live_video, resolved)
    return video


def _video_temp_dir() -> Path:
    try:
        import folder_paths

        base = Path(folder_paths.get_temp_directory()) / "sparkray"
    except Exception:
        base = Path(tempfile.gettempdir()) / "sparkray-comfyui-media"
    base.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - VIDEO_TEMP_TTL_SECONDS
    current_prefix = _video_file_prefix()
    with _live_video_lock:
        live = set(_live_video_files)
    # Age-based cleanup strictly targets orphaned temp files from previous/dead processes;
    # live VideoFromFile outputs of this process are never deleted while still referenced.
    with contextlib.suppress(OSError):
        for entry in base.iterdir():
            if not entry.is_file():
                continue
            if entry.name.startswith(current_prefix):
                continue
            resolved = entry.resolve()
            if resolved in live:
                continue
            with contextlib.suppress(OSError):
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
    return base


def _cleanup_temp_files(paths: list[Path]) -> None:
    for path in paths:
        with contextlib.suppress(OSError):
            path.unlink()


async def _encode_and_upload_many(
    client: SparkRayClient,
    items: list[Any],
    encoder: Any,
) -> list[str]:
    semaphore = asyncio.Semaphore(UPLOAD_CONCURRENCY)

    async def one(item: Any) -> str:
        async with semaphore:
            data, content_type = await asyncio.to_thread(encoder, item)
            return await _upload(client, data, content_type)

    return list(await asyncio.gather(*(one(item) for item in items)))


def _content_type_for_path(path: str) -> str:
    guessed, _ = mimetypes.guess_type(path)
    suffix = os.path.splitext(path)[1].lower()
    overrides = {
        ".md": "text/markdown",
        ".markdown": "text/markdown",
        ".key": "application/vnd.apple.keynote",
        ".pages": "application/vnd.apple.pages",
        ".numbers": "application/vnd.apple.numbers",
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
    }
    return overrides.get(suffix) or guessed or "application/octet-stream"


def _input_file(name: str) -> str:
    """Resolve a file name inside ComfyUI's input folder, and nowhere else.

    Workflows are shared freely, so a path typed into a node must not be able to reach outside
    the folder meant for inputs (a workflow pointing at ~/.ssh would otherwise upload it).
    """
    import folder_paths

    base = os.path.realpath(folder_paths.get_input_directory())
    candidate = os.path.realpath(os.path.join(base, name))
    if os.path.commonpath([base, candidate]) != base:
        raise ValueError(
            f"{name} is outside ComfyUI's input folder. Put the file in {base} and give its name, "
            "or use an https:// link."
        )
    if not os.path.isfile(candidate):
        raise ValueError(f"{name} was not found in ComfyUI's input folder ({base}).")
    return candidate


def _socket_values(value: Any) -> list[Any]:
    """Values connected to an Autogrow group, in socket order."""
    if value is None:
        return []
    if isinstance(value, dict):

        def index(key: str) -> int:
            match = re.search(r"(\d+)$", key)
            return int(match.group(1)) if match else 0

        return [value[k] for k in sorted(value, key=index) if value[k] is not None]
    return [value]


async def _field_value(client: SparkRayClient, spec: FieldSpec, raw: Any) -> Any:
    if spec.kind == "image":
        pictures = media.split_image_batch(raw)
        if not pictures:
            return OMIT
        if len(pictures) > 1:
            log.info("SparkRay: '%s' takes one image; using the first of %d", spec.label, len(pictures))
        data, content_type = await asyncio.to_thread(media.encode_image, pictures[0])
        return await _upload(client, data, content_type)
    if spec.kind == "images":
        pictures = [p for value in _socket_values(raw) for p in media.split_image_batch(value)]
        if not pictures:
            return OMIT
        return await _encode_and_upload_many(client, pictures, media.encode_image)
    if spec.kind == "video":
        if raw is None:
            return OMIT
        data, content_type = await asyncio.to_thread(media.encode_video, raw)
        return await _upload(client, data, content_type)
    if spec.kind == "videos":
        clips = _socket_values(raw)
        return await _encode_and_upload_many(client, clips, media.encode_video) if clips else OMIT
    if spec.kind == "audio":
        if raw is None:
            return OMIT
        data, content_type = await asyncio.to_thread(media.encode_audio, raw)
        return await _upload(client, data, content_type)
    if spec.kind == "audios":
        clips = _socket_values(raw)
        return await _encode_and_upload_many(client, clips, media.encode_audio) if clips else OMIT
    if spec.kind == "loras":
        return list(raw) if raw else OMIT
    if spec.kind == "file":
        text = str(raw or "").strip()
        if not text:
            return OMIT
        if text.startswith(("http://", "https://", "sparkray://")):
            return text
        path = _input_file(text)
        data = await asyncio.to_thread(_read_input_file, path)
        return await _upload(client, data, _content_type_for_path(path))
    value = widget_to_value(spec, raw)
    if value is not OMIT and spec.kind == "string" and spec.required and not str(value).strip():
        raise ValueError(f"'{spec.label}' is required")
    return value


def _input_for(spec: FieldSpec) -> io.Input:
    common = {"tooltip": spec.tooltip or None}
    optional = not spec.required
    label = spec.label if spec.label != spec.name else None
    if spec.kind in ("image", "video", "audio"):
        socket = {"image": io.Image, "video": io.Video, "audio": io.Audio}[spec.kind]
        return socket.Input(spec.name, display_name=label, optional=optional, **common)
    if spec.kind in ("images", "videos", "audios"):
        socket = {"images": io.Image, "videos": io.Video, "audios": io.Audio}[spec.kind]
        # Sockets are named after the field (reference_image_0, reference_image_1...), since the
        # group label itself is not drawn on the node.
        stem = re.sub(r"_urls?$", "", spec.name)
        prefix = f"{stem}_"
        return io.Autogrow.Input(
            spec.name,
            template=io.Autogrow.TemplatePrefix(
                socket.Input(stem, optional=spec.min_items == 0),
                prefix=prefix,
                min=spec.min_items,
                max=spec.max_items,
            ),
            display_name=label,
            optional=optional,
            **common,
        )
    if spec.kind == "loras":
        return LORAS.Input(spec.name, display_name=label, optional=True, **common)
    if spec.kind in ("int_socket", "float_socket"):
        number = io.Int if spec.kind == "int_socket" else io.Float
        return number.Input(spec.name, display_name=label, optional=True, force_input=True, **common)
    widget = {"advanced": spec.advanced or None, "display_name": label, **common}
    if spec.kind == "combo":
        return io.Combo.Input(spec.name, options=spec.options, default=spec.default, **widget)
    if spec.kind == "bool":
        return io.Boolean.Input(spec.name, default=bool(spec.default), **widget)
    if spec.kind == "int":
        extra: dict[str, Any] = {}
        if spec.seed:
            # Fixed, not randomize: every run is billed, so queueing the same workflow twice
            # should reuse the cached result instead of paying for a second one by surprise.
            extra["control_after_generate"] = io.ControlAfterGenerate.fixed
        if spec.slider:
            extra["display_mode"] = io.NumberDisplay.slider
        return io.Int.Input(
            spec.name,
            default=int(spec.default),
            min=int(spec.minimum) if spec.minimum is not None else -(2**31),
            max=int(spec.maximum) if spec.maximum is not None else 2**31 - 1,
            step=int(spec.step or 1),
            **extra,
            **widget,
        )
    if spec.kind == "float":
        extra = {"display_mode": io.NumberDisplay.slider} if spec.slider else {}
        step = float(spec.step or 0.01)
        return io.Float.Input(
            spec.name,
            default=float(spec.default),
            min=float(spec.minimum) if spec.minimum is not None else -1e9,
            max=float(spec.maximum) if spec.maximum is not None else 1e9,
            step=step,
            round=step,
            **extra,
            **widget,
        )
    if spec.kind in ("string", "file", "json"):
        placeholder = "File name in ComfyUI/input, or an https:// link" if spec.kind == "file" else None
        return io.String.Input(
            spec.name,
            default=str(spec.default or ""),
            multiline=spec.multiline,
            placeholder=placeholder,
            **widget,
        )
    raise ValueError(f"unhandled field kind {spec.kind}")


def _outputs_for(plan: OutputPlan) -> list[io.Output]:
    task_id = io.String.Output(
        "task_id", display_name="task id", tooltip="The SparkRay task id, for the console logs or support."
    )
    if plan.primary == "image":
        outputs: list[io.Output] = [io.Image.Output("images", display_name="images")]
        if plan.alpha:
            outputs.append(
                io.Mask.Output("alpha", display_name="alpha", tooltip="Transparency of each image: 1 is opaque.")
            )
        return [*outputs, task_id]
    if plan.primary == "video":
        outputs = [io.Video.Output("video", display_name="video")]
        if plan.last_frame:
            outputs.append(
                io.Image.Output("last_frame", display_name="last frame", tooltip="Needs return_last_frame turned on.")
            )
        return [*outputs, task_id]
    if plan.primary == "audio":
        return [
            io.Audio.Output(
                "audio",
                display_name="audio",
                tooltip="Several results come back as a batch; Save Audio writes one file each.",
            ),
            task_id,
        ]
    if plan.primary == "text":
        return [io.String.Output("text", display_name="text"), task_id]
    return [
        io.Image.Output("previews", display_name="previews"),
        io.String.Output("text", display_name="text"),
        task_id,
    ]


def _suffix_for_asset(asset: dict[str, Any]) -> str:
    mime = str(asset.get("mime") or "").split(";")[0].strip()
    if mime:
        ext = mimetypes.guess_extension(mime)
        if ext:
            return ext
    return ""


async def _download_all_to_files(
    client: SparkRayClient,
    task_id: str,
    assets: list[dict[str, Any]],
    prefix: str,
    limit: int | None = None,
    *,
    directory: Path | None = None,
    file_prefix: str = "sparkray-dl-",
) -> list[Path]:
    """Stream matching output files directly to disk in chunks so large media never buffers in RAM.

    If any sibling download fails, every already-downloaded temp file from the batch is cleaned up.
    """
    wanted = [
        a
        for a in assets
        if str(a.get("mime") or "").startswith(prefix) and not a.get("unavailable") and (a.get("url") or a.get("key"))
    ]
    if limit is not None:
        wanted = wanted[:limit]

    async def fetch(asset: dict[str, Any]) -> Path:
        url = str(asset.get("url") or "") or await client.download_url(task_id, str(asset["key"]))
        path, _ = await client.download_to_file(
            url,
            prefix=file_prefix,
            suffix=_suffix_for_asset(asset),
            directory=directory,
        )
        return path

    outcomes = await asyncio.gather(*(fetch(a) for a in wanted), return_exceptions=True)
    paths: list[Path] = []
    first_error: BaseException | None = None
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            if first_error is None:
                first_error = outcome
        else:
            paths.append(outcome)
    if first_error is not None:
        await asyncio.to_thread(_cleanup_temp_files, paths)
        raise first_error
    return paths


async def _collect_outputs(client: SparkRayClient, plan: OutputPlan, task: dict[str, Any]) -> list[Any]:
    from comfy_execution.graph_utils import ExecutionBlocker

    task_id = str(task.get("taskId") or "")
    assets = output_assets(task)
    if plan.primary == "image":
        paths = await _download_all_to_files(client, task_id, assets, "image/")
        try:
            images, alpha = await asyncio.to_thread(media.decode_images, paths)
        finally:
            await asyncio.to_thread(_cleanup_temp_files, paths)
        return [images, alpha, task_id] if plan.alpha else [images, task_id]
    if plan.primary == "video":
        video_dir = await asyncio.to_thread(_video_temp_dir)
        video_paths = await _download_all_to_files(
            client,
            task_id,
            assets,
            "video/",
            limit=1,
            directory=video_dir,
            file_prefix=_video_file_prefix(),
        )
        if not video_paths:
            raise ValueError(f"task {task_id} finished without a video")
        video_path = video_paths[0]
        _mark_live_video(video_path)
        try:
            decoded_video = _bind_live_video(await asyncio.to_thread(media.decode_video, video_path), video_path)
        except BaseException:
            _release_live_video(video_path.resolve())
            raise
        result: list[Any] = [decoded_video]
        if plan.last_frame:
            frame_paths = await _download_all_to_files(client, task_id, assets, "image/", limit=1)
            try:
                result.append(
                    (await asyncio.to_thread(media.decode_images, frame_paths))[0]
                    if frame_paths
                    else ExecutionBlocker("Turn on return_last_frame on the SparkRay node to get the last frame.")
                )
            finally:
                await asyncio.to_thread(_cleanup_temp_files, frame_paths)
        return [*result, task_id]
    if plan.primary == "audio":
        audio_paths = await _download_all_to_files(client, task_id, assets, "audio/")
        try:
            clips = [await asyncio.to_thread(media.decode_audio, p) for p in audio_paths]
        finally:
            await asyncio.to_thread(_cleanup_temp_files, audio_paths)
        if not clips:
            raise ValueError(f"task {task_id} finished without audio")
        batched = await asyncio.to_thread(_audio_batch, clips)
        return [batched, task_id]
    if plan.primary == "text":
        return [_task_text(task), task_id]
    paths = await _download_all_to_files(client, task_id, assets, "image/")
    try:
        previews = (
            (await asyncio.to_thread(media.decode_images, paths))[0]
            if paths
            else await asyncio.to_thread(media.empty_image)
        )
    finally:
        await asyncio.to_thread(_cleanup_temp_files, paths)
    return [previews, _task_text(task), task_id]


def _task_text(task: dict[str, Any]) -> str:
    text = output_text(task)
    if text is not None:
        return text
    output = task.get("output")
    if isinstance(output, dict):
        rest = {k: v for k, v in output.items() if k != "assets"}
        if rest:
            return json.dumps(rest, ensure_ascii=False, indent=2)
    return ""


def _audio_batch(clips: list[dict[str, Any]]) -> dict[str, Any]:
    """Several clips as one AUDIO batch, padded to the longest and matched on sample rate."""
    import torch

    rate = clips[0]["sample_rate"]
    channels = max(c["waveform"].shape[1] for c in clips)
    waves = []
    for clip in clips:
        wave = clip["waveform"][0]
        if clip["sample_rate"] != rate:
            length = round(wave.shape[1] * rate / clip["sample_rate"])
            wave = torch.nn.functional.interpolate(wave.unsqueeze(0), size=length, mode="linear", align_corners=False)[
                0
            ]
        if wave.shape[0] < channels:
            wave = wave.repeat(channels // wave.shape[0], 1)[:channels]
        waves.append(wave)
    length = max(w.shape[1] for w in waves)
    padded = [torch.nn.functional.pad(w, (0, length - w.shape[1])) for w in waves]
    return {"waveform": torch.stack(padded), "sample_rate": rate}


def _is_interrupt(error: BaseException) -> bool:
    return type(error).__name__ == "InterruptProcessingException"


async def run_model(
    model: dict[str, Any],
    specs: list[FieldSpec],
    plan: OutputPlan,
    node_id: str | None,
    values: dict[str, Any],
    rerun: Any = None,
) -> list[Any]:
    """Quote, check against the per-run limit, create, wait, download. See ``runner`` and ``spend``."""
    api_key, _ = config.get_api_key()
    if not api_key:
        raise ValueError(NO_KEY_MESSAGE)
    model_id = str(model["model"])
    limit = config.get_max_cost_per_run()
    started = time.monotonic()

    def show(text: str) -> None:
        _show(node_id, text)

    async with SparkRayClient(api_key, config.get_base_url(), interrupt_check=_interrupt_check) as client:
        show("Preparing inputs...")
        payload: dict[str, Any] = {}
        target = _cast_field(specs)
        reference = values.get("cast_reference")
        for spec in specs:
            if spec is target and reference:
                if _socket_values(values.get(spec.name)):
                    raise ValueError(f"Connect either {spec.name} or Cast, not both.")
                uri = _cast_uri(reference)
                payload[spec.name] = [uri] if spec.kind == "images" else uri
                continue
            value = await _field_value(client, spec, values.get(spec.name))
            if spec is target and spec.required and value is OMIT:
                raise ValueError(f"Connect {spec.name} or a Cast reference.")
            if value is not OMIT:
                payload[spec.name] = value

        run = runner.fingerprint(api_key, node_id, model_id, payload, rerun)
        try:
            final = await runner.run_paid_task(client, model_id, payload, limit=limit, run=run, show=show)
        except BaseException as error:
            if _is_interrupt(error):
                attempt = runner.pending_attempt(run)
                if attempt is not None and attempt.task_id:
                    log.warning(
                        "SparkRay: stopped waiting for task %s. It keeps running on SparkRay and is billed "
                        "normally; get its result with the SparkRay Task Result node.",
                        attempt.task_id,
                    )
                    show(f"Stopped waiting. Task {attempt.task_id} keeps running on SparkRay.")
            raise

        task_id = str(final.get("taskId") or "")
        show("Downloading result...")
        outputs = await _collect_outputs(client, plan, final)
        summary = " ".join(p for p in (f"Done in {int(time.monotonic() - started)}s.", runner.charge_line(final)) if p)
        show(f"{summary}\nTask {task_id}")
        return outputs


def _cast_field(specs: list[FieldSpec]) -> FieldSpec | None:
    for name in ("reference_image_urls", "image_url", "image_urls", "reference_image_url"):
        for spec in specs:
            if spec.name == name and spec.kind in ("image", "images") and spec.min_items <= 1:
                return spec
    return None


def _cast_uri(value: str) -> str:
    if not re.fullmatch(r"sparkray://a/[a-zA-Z0-9_-]+", value):
        raise ValueError("Connect a saved image reference from SparkRay Character.")
    return value


def _inputs_for(specs: list[FieldSpec]) -> list[Any]:
    target = _cast_field(specs)
    inputs = [_input_for(replace(spec, required=False, min_items=0) if spec is target else spec) for spec in specs]
    if target:
        inputs.append(io.String.Input(
            "cast_reference", optional=True, force_input=True, display_name=f"Cast instead of {target.name}",
        ))
    if needs_rerun_seed(specs):
        inputs.append(
            io.Int.Input(
                RERUN_SEED,
                default=0,
                min=0,
                max=2**31 - 1,
                # Fixed for the same reason as a real seed: queueing twice must not bill twice.
                control_after_generate=io.ControlAfterGenerate.fixed,
                tooltip=RERUN_SEED_TOOLTIP,
            )
        )
    return inputs


def make_model_node(model: dict[str, Any]) -> type[io.ComfyNode]:
    specs = build_fields(model.get("inputSchema") or {})
    plan = plan_outputs(model)
    node_id = node_id_for(str(model["model"]))
    badge = badge_for(model)
    description = "\n\n".join(
        part
        for part in (
            str(model.get("summary") or "").strip(),
            describe_price(badge),
            f"Model: {model['model']}",
            f"Docs and examples: {model_page(model)}" if model.get("familyPageSlug") else "",
        )
        if part
    )
    aliases = [str(model["model"]), "sparkray"]
    family = model.get("familyDisplayName")
    if family:
        aliases.append(str(family))

    def define_schema(cls: type[io.ComfyNode]) -> io.Schema:
        return io.Schema(
            node_id=node_id,
            display_name=str(model.get("displayName") or model["model"]),
            category=category_for(model),
            description=description,
            inputs=_inputs_for(specs),
            outputs=_outputs_for(plan),
            hidden=[io.Hidden.unique_id],
            search_aliases=aliases,
        )

    async def execute(cls: type[io.ComfyNode], **kwargs: Any) -> io.NodeOutput:
        unique_id = cls.hidden.unique_id if cls.hidden is not None else None
        rerun = kwargs.pop(RERUN_SEED, None) if needs_rerun_seed(specs) else None
        outputs = await run_model(model, specs, plan, unique_id, kwargs, rerun)
        return io.NodeOutput(*outputs)

    return type(
        node_id,
        (io.ComfyNode,),
        {"define_schema": classmethod(define_schema), "execute": classmethod(execute)},
    )


# -- LoRA ------------------------------------------------------------------


class SparkRayLoRA(io.ComfyNode):
    @classmethod
    def define_schema(cls) -> io.Schema:
        return io.Schema(
            node_id="SparkRay_LoRA",
            display_name="SparkRay LoRA",
            category="SparkRay/Utils",
            description=(
                "Adds a LoRA weights file to a SparkRay LoRA model. Chain several of these to "
                "stack LoRAs; each model accepts up to three."
            ),
            inputs=[
                io.String.Input(
                    "url",
                    default="",
                    placeholder="https://.../weights.safetensors",
                    tooltip=(
                        "Direct public http(s) link to a .safetensors LoRA file. A repository name such as "
                        "owner/repo is not accepted."
                    ),
                ),
                io.Float.Input(
                    "scale",
                    default=1.0,
                    min=0.0,
                    max=4.0,
                    step=0.05,
                    round=0.01,
                    tooltip="Strength of this LoRA, 0 to 4.",
                ),
                LORAS.Input("loras", optional=True, tooltip="LoRAs from another SparkRay LoRA node."),
                io.Boolean.Input(
                    "use_access_token",
                    default=False,
                    advanced=True,
                    tooltip=(
                        f"For a private or gated file on {LORA_TOKEN_HOST} only: SparkRay imports it with the "
                        f"access token from the {LORA_TOKEN_ENV} environment variable. The token is sent only "
                        "for that one download, never saved in the workflow. Links on any other host do not "
                        "accept a token."
                    ),
                ),
            ],
            outputs=[LORAS.Output("loras", display_name="loras")],
            hidden=[io.Hidden.unique_id],
            search_aliases=["lora", "sparkray lora"],
        )

    @classmethod
    async def execute(
        cls,
        url: str,
        scale: float,
        loras: list[dict[str, Any]] | None = None,
        use_access_token: bool = False,
    ) -> io.NodeOutput:
        stack = list(loras or [])
        if not url.strip():
            return io.NodeOutput(stack)
        link, token = lora_link(url, use_token=use_access_token, token=os.environ.get(LORA_TOKEN_ENV, ""))
        path = link
        if token:
            api_key, _ = config.get_api_key()
            if not api_key:
                raise ValueError(NO_KEY_MESSAGE)
            node_id = cls.hidden.unique_id if cls.hidden is not None else None
            _show(node_id, "Importing the LoRA file...")
            async with SparkRayClient(api_key, config.get_base_url(), interrupt_check=_interrupt_check) as client:
                path = await client.import_file(link, token=token)
            _show(node_id, "LoRA file imported.")
        stack.append({"path": path, "scale": round(float(scale), 4)})
        return io.NodeOutput(stack)


# -- Task result -----------------------------------------------------------


class SparkRayCharacter(io.ComfyNode):
    """Read Cast metadata and stable image references, without persisting preview links."""

    @classmethod
    def define_schema(cls) -> io.Schema:
        return io.Schema(
            node_id="SparkRay_Character", display_name="SparkRay Character (Cast)", category="SparkRay/Utils",
            description="Enter a Cast ID or an exact character name. Connect the image reference to a Cast input.",
            inputs=[
                io.String.Input("character", default=""),
                io.Int.Input("image_index", default=0, min=0, max=9999),
            ],
            outputs=[
                io.String.Output("reference", display_name="image reference"),
                io.String.Output("references", display_name="all image references (JSON)"),
                io.String.Output("metadata", display_name="character (JSON)"),
            ],
        )

    @classmethod
    async def execute(cls, character: str, image_index: int = 0) -> io.NodeOutput:
        query = character.strip()
        if not query:
            raise ValueError("Enter a Cast character ID or exact name.")
        api_key, _ = config.get_api_key()
        if not api_key:
            raise ValueError(NO_KEY_MESSAGE)
        async with SparkRayClient(api_key, config.get_base_url(), interrupt_check=_interrupt_check) as client:
            cursor = ""
            seen: set[str] = set()
            matches = []
            while True:
                page = await client.characters(cursor)
                entries = [item for item in page.get("items", []) if item.get("kind") == "character"]
                if any(item.get("id") == query for item in entries):
                    matches = [query]
                    break
                matches.extend(item["id"] for item in entries if item.get("name") == query)
                cursor = page.get("nextCursor") or ""
                if not cursor:
                    break
                if cursor in seen:
                    raise ValueError("Could not finish reading Cast. Try again.")
                seen.add(cursor)
            if len(matches) != 1:
                raise ValueError("No unique Cast match. Check the name or enter the character ID.")
            entity = await client.character(matches[0])
        if entity.get("kind") != "character" or entity.get("id") != matches[0]:
            raise ValueError("The selected character is no longer available.")
        refs = []
        for asset in entity.get("assets", []):
            if asset.get("kind") == "image" and asset.get("id"):
                refs.append(_cast_uri("sparkray://a/" + asset["id"]))
        if not 0 <= image_index < len(refs):
            raise ValueError(f"Choose an available image. This character has {len(refs)} saved images.")
        fields = ("id", "name", "kind", "description", "note", "coverAssetId", "likenessConsentAt")
        metadata = {key: entity[key] for key in fields if key in entity}
        return io.NodeOutput(refs[image_index], json.dumps(refs), json.dumps(metadata, ensure_ascii=False))


class SparkRayPromptEnhance(io.ComfyNode):
    """A paid prompt rewrite, separate from generation."""

    @classmethod
    def define_schema(cls) -> io.Schema:
        return io.Schema(
            node_id="SparkRay_PromptEnhance",
            display_name="SparkRay Prompt Enhance",
            category="SparkRay/Utils",
            description="Rewrite a prompt. The maximum USD reservation must fit your per-run limit.",
            inputs=[
                io.String.Input("prompt", multiline=True, default=""),
                io.Combo.Input(
                    "task_type",
                    options=[
                        "text-to-image", "image-edit", "image-to-image", "text-to-video", "image-to-video",
                        "reference-to-video", "video-edit", "video-extend", "character-animation", "chat",
                    ],
                    default="text-to-image",
                ),
                io.Combo.Input(
                    "approach", options=["balanced", "expand", "tighten", "polish", "structure"], default="balanced"
                ),
                io.Combo.Input(
                    "look",
                    options=["none", "cinematic", "photoreal", "anime", "illustration", "3d-render", "product-shot"],
                    default="none",
                ),
            ],
            outputs=[
                io.String.Output("prompt", display_name="enhanced prompt"),
                io.String.Output("cost_usd", display_name="cost (USD)"),
                io.String.Output("task_id", display_name="task id"),
            ],
        )

    @classmethod
    async def execute(cls, prompt: str, task_type: str, approach: str, look: str) -> io.NodeOutput:
        prompt = prompt.strip()
        if not 1 <= len(prompt) <= 4000:
            raise ValueError("Enter a prompt with 1 to 4000 characters.")
        api_key, _ = config.get_api_key()
        if not api_key:
            raise ValueError(NO_KEY_MESSAGE)
        async with SparkRayClient(api_key, config.get_base_url(), interrupt_check=_interrupt_check) as client:
            offer = await client.prompt_enhance_offer()
            maximum = spend.usable_quote({"amountUsd": offer.get("maxCostUsd")})
            spend.check(maximum, config.get_max_cost_per_run())
            result = await client.enhance_prompt(
                prompt, task_type=task_type, approach=approach, look="" if look == "none" else look,
                idempotency_key=str(uuid.uuid4()),
            )
        return io.NodeOutput(result["prompt"], result.get("costUsd", ""), result.get("taskId", ""))


class SparkRayTaskResult(io.ComfyNode):
    """Reads a task that was already started. It never creates or pays for anything."""

    @classmethod
    def define_schema(cls) -> io.Schema:
        return io.Schema(
            node_id="SparkRay_TaskResult",
            display_name="SparkRay Task Result",
            category="SparkRay/Utils",
            description=(
                "Gets the result of a SparkRay task by its task ID, for example after a wait timed out or "
                "was cancelled. It waits for the task to finish and downloads its files. It only reads: it "
                "never starts a task and never charges anything."
            ),
            inputs=[
                io.String.Input(
                    "task_id",
                    default="",
                    placeholder="sr_...",
                    tooltip="The task ID shown on the model node, or in the console logs.",
                ),
            ],
            outputs=[
                io.Image.Output("images", display_name="images"),
                io.Video.Output("video", display_name="video"),
                io.Audio.Output("audio", display_name="audio"),
                io.String.Output("text", display_name="text"),
                io.String.Output("task_id", display_name="task id"),
            ],
            hidden=[io.Hidden.unique_id],
            search_aliases=["task id", "result", "sparkray result"],
        )

    @classmethod
    async def execute(cls, task_id: str) -> io.NodeOutput:
        from comfy_execution.graph_utils import ExecutionBlocker

        task_id = task_id.strip()
        if not task_id:
            raise ValueError("Paste a task ID (it starts with sr_) into the task_id field.")
        api_key, _ = config.get_api_key()
        if not api_key:
            raise ValueError(NO_KEY_MESSAGE)
        node_id = cls.hidden.unique_id if cls.hidden is not None else None
        async with SparkRayClient(api_key, config.get_base_url(), interrupt_check=_interrupt_check) as client:

            def on_poll(record: dict[str, Any], elapsed: float) -> None:
                state = str(record.get("state") or "")
                _show(node_id, f"{state.capitalize()} {int(elapsed)}s\nTask {task_id}")

            task = await client.wait_for_task(task_id, on_poll=on_poll)
            if task.get("state") != "succeeded":
                raise SparkRayTaskFailed(task)
            if not output_available(task):
                raise SparkRayApiError(
                    f"Task {task_id} succeeded, but its output files are no longer available "
                    f"({task.get('contentState')})",
                    status=410,
                )
            _show(node_id, "Downloading result...")
            assets = output_assets(task)
            video_dir = await asyncio.to_thread(_video_temp_dir)
            image_paths: list[Path] = []
            video_paths: list[Path] = []
            audio_paths: list[Path] = []
            try:
                image_paths = await _download_all_to_files(client, task_id, assets, "image/")
                video_paths = await _download_all_to_files(
                    client,
                    task_id,
                    assets,
                    "video/",
                    limit=1,
                    directory=video_dir,
                    file_prefix=_video_file_prefix(),
                )
                audio_paths = await _download_all_to_files(client, task_id, assets, "audio/")
            except BaseException:
                await asyncio.to_thread(_cleanup_temp_files, [*image_paths, *video_paths, *audio_paths])
                raise

        def missing(kind: str) -> Any:
            return ExecutionBlocker(f"Task {task_id} has no {kind} output.")

        video_bound = False
        try:
            decoded_images = (
                (await asyncio.to_thread(media.decode_images, image_paths))[0] if image_paths else missing("image")
            )
            if video_paths:
                _mark_live_video(video_paths[0])
                decoded_video = _bind_live_video(
                    await asyncio.to_thread(media.decode_video, video_paths[0]), video_paths[0]
                )
                video_bound = True
            else:
                decoded_video = missing("video")
            if audio_paths:
                decoded_clips = [await asyncio.to_thread(media.decode_audio, p) for p in audio_paths]
                decoded_audio = await asyncio.to_thread(_audio_batch, decoded_clips)
            else:
                decoded_audio = missing("audio")
        except BaseException:
            if video_paths and not video_bound:
                _release_live_video(video_paths[0].resolve())
            raise
        finally:
            await asyncio.to_thread(_cleanup_temp_files, [*image_paths, *audio_paths])

        charge = runner.charge_line(task)
        _show(node_id, f"Done. {charge}\nTask {task_id}" if charge else f"Done.\nTask {task_id}")
        return io.NodeOutput(
            decoded_images,
            decoded_video,
            decoded_audio,
            _task_text(task),
            task_id,
        )


# -- Chat ------------------------------------------------------------------


def make_chat_node(chat_models: list[dict[str, Any]]) -> type[io.ComfyNode] | None:
    ids = [str(m["model"]) for m in chat_models]
    if not ids:
        return None
    preferred = next((i for i in CHAT_DEFAULTS if i in ids), ids[0])

    class SparkRayChat(io.ComfyNode):
        @classmethod
        def define_schema(cls) -> io.Schema:
            return io.Schema(
                node_id="SparkRay_Chat",
                display_name="SparkRay Chat",
                category="SparkRay/Text",
                description=(
                    "Ask a SparkRay text model and get its answer as a string, for example to "
                    "write or refine a prompt. Images are sent along when the model reads images; "
                    "a model that does not is refused with nothing charged."
                ),
                inputs=[
                    io.Combo.Input("model", options=ids, default=preferred),
                    io.String.Input("prompt", multiline=True, default=""),
                    io.String.Input(
                        "system", multiline=True, default="", tooltip="Optional instructions for the model."
                    ),
                    io.Autogrow.Input(
                        "images",
                        template=io.Autogrow.TemplatePrefix(
                            io.Image.Input("image", optional=True), prefix="image_", min=0, max=8
                        ),
                        optional=True,
                    ),
                    io.Int.Input(
                        "max_tokens",
                        default=2048,
                        min=1,
                        max=200000,
                        tooltip="Upper bound on the answer length, reasoning included.",
                    ),
                    io.Float.Input(
                        "temperature",
                        default=-1.0,
                        min=-1.0,
                        max=2.0,
                        step=0.05,
                        round=0.01,
                        tooltip="-1 leaves it to the model.",
                        advanced=True,
                    ),
                    io.Int.Input(
                        "seed",
                        default=0,
                        min=0,
                        max=2**31 - 1,
                        control_after_generate=io.ControlAfterGenerate.fixed,
                        tooltip="Changing it asks again; the model may still answer the same way.",
                        advanced=True,
                    ),
                ],
                outputs=[io.String.Output("text", display_name="text")],
                hidden=[io.Hidden.unique_id],
                search_aliases=["llm", "gpt", "prompt", "sparkray chat"],
            )

        @classmethod
        async def execute(
            cls,
            model: str,
            prompt: str,
            system: str,
            max_tokens: int,
            temperature: float,
            seed: int,
            images: Any = None,
        ) -> io.NodeOutput:
            api_key, _ = config.get_api_key()
            if not api_key:
                raise ValueError(NO_KEY_MESSAGE)
            if not prompt.strip():
                raise ValueError("The prompt is empty.")
            node_id = cls.hidden.unique_id if cls.hidden is not None else None
            async with SparkRayClient(api_key, config.get_base_url(), interrupt_check=_interrupt_check) as client:
                content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
                pictures = [p for v in _socket_values(images) for p in media.split_image_batch(v)]
                if pictures:
                    uris = await _encode_and_upload_many(client, pictures, media.encode_image)
                    for uri in uris:
                        content.append({"type": "image_url", "image_url": {"url": uri}})
                messages: list[dict[str, Any]] = []
                if system.strip():
                    messages.append({"role": "system", "content": system})
                messages.append({"role": "user", "content": content if pictures else prompt})
                body: dict[str, Any] = {"model": model, "messages": messages, "max_tokens": max_tokens}
                if temperature >= 0:
                    body["temperature"] = temperature
                _show(node_id, "Asking...")
                answer = await client.chat_completion(body, idempotency_key=str(uuid.uuid4()))
            choices = answer.get("choices") or []
            message = (choices[0] or {}).get("message") if choices else None
            text = (message or {}).get("content") if isinstance(message, dict) else None
            if isinstance(text, list):
                text = "".join(str(part.get("text") or "") for part in text if isinstance(part, dict))
            if not isinstance(text, str):
                raise ValueError("The model returned no text.")
            usage = answer.get("usage") or {}
            _show(node_id, f"{usage.get('total_tokens', '?')} tokens")
            return io.NodeOutput(text)

    return SparkRayChat


def _badge_labels(specs: list[FieldSpec], badge: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Dropdown label -> pricing value, for the pricing fields whose labels differ from values."""
    fields = set(badge.get("fields") or [])
    labels: dict[str, dict[str, str]] = {}
    for spec in specs:
        if spec.kind != "combo" or spec.name not in fields:
            continue
        mapping = {
            label: (str(value).lower() if isinstance(value, bool) else str(value))
            for label, value in zip(spec.options, spec.option_values, strict=True)
            if value is not OMIT
        }
        if any(label != value for label, value in mapping.items()):
            labels[spec.name] = mapping
    return labels


def build_all(items: list[dict[str, Any]]) -> tuple[list[type[io.ComfyNode]], dict[str, Any]]:
    """Node classes for the catalogue, plus the price badge table keyed by node type."""
    nodes: list[type[io.ComfyNode]] = [SparkRayLoRA, SparkRayTaskResult, SparkRayPromptEnhance, SparkRayCharacter]
    badges: dict[str, Any] = {}
    seen: set[str] = set()
    chat_models: list[dict[str, Any]] = []
    for model in items:
        if model.get("enabled") is False:
            continue
        if model.get("modality") == "text" or "chat" in (model.get("tasks") or []):
            chat_models.append(model)
            continue
        node_id = node_id_for(str(model["model"]))
        if node_id in seen:
            log.warning("SparkRay: two models map to node type %s; keeping the first", node_id)
            continue
        try:
            node = make_model_node(model)
            node.GET_SCHEMA()  # fail here, per model, rather than taking the whole extension down
        except Exception as error:
            log.warning("SparkRay: skipped %s: %s", model.get("model"), error)
            continue
        seen.add(node_id)
        nodes.append(node)
        badge = badge_for(model)
        if badge:
            badge["labels"] = _badge_labels(build_fields(model.get("inputSchema") or {}), badge)
            badges[node_id] = badge
    chat = make_chat_node(chat_models)
    if chat is not None:
        nodes.append(chat)
    return nodes, badges
