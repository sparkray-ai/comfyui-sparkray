# Changelog

## 0.2.1 - 2026-12-26

### Changed

- Hardened polling backoff, retry, and jitter handling; added shared per-loop `aiohttp` sessions, off-thread media processing, streaming output downloads, and lazy catalog loading.
- Updated setup guide link in `README.md` to the canonical `/comfyui` page.

### Fixed

- Refcounted shared `aiohttp` sessions per event loop, bound video temporary file cleanup via `weakref.finalize`, deduplicated concurrent uploads, and cleaned up partial downloads on failure.

## 0.2.0 - 2026-12-21

### Added

- Prompt Enhance with a per-run USD check and 22 new entries in the offline catalog.
- Spend guard on every paid model node: the run is quoted first (free), and is only created when the
  quote has a usable positive price and its worst case is within the per-run limit. The create sends
  `expectedCost` set to the quoted amount.
- The per-run limit can also be set with `SPARKRAY_MAX_COST_PER_RUN`, which wins over Settings.
- SparkRay Task Result node: waits for an existing task by its task ID and returns its images, video,
  audio and text. It only reads and never charges.
- SparkRay LoRA `use_access_token` switch: imports a private or gated `huggingface.co` file with the
  token from `SPARKRAY_LORA_TOKEN`, sent only for that download and never saved in the workflow.
- Queueing a run again after an ambiguous create, a wait timeout or a cancel resends the same request
  under the same idempotency key, so the existing task is picked up instead of a second one.
- Output files that carry only a key are downloaded through a short-lived download URL.
- Offline tests for the spend guard, the run flow, the node module (against a stub of ComfyUI's node
  API) and every example workflow.

### Changed

- A per-run limit is now required for paid runs. Without one, a node shows the quoted price and stops
  without submitting anything.
- Tasks are created with `POST /v1/tasks` and read with `GET /v1/tasks/{id}`.
- Both API error formats become one error type with the HTTP status, code, type, message, reason and
  request ID, and a one-line action (top up, key permission, key cap, rate limit, model unavailable).
- Retries follow one bounded policy: up to two retries with backoff for reads, quotes and keyed
  creates; `Retry-After` honoured up to a minute; a chat request is never resent automatically.
- Waiting follows the task's deadline; a wait timeout reports the task ID, which keeps running.
- A task's charge is shown as `Held` until it is settled and as `Charged` once it is.
- The balance routes return the API's `balance`, `available`, `held` and `currency` fields.
- Price badges and notices never show a missing or zero price as `$0`.

### Removed

- Quote fields the API does not send (`quoteId`, `estimatedCost` and `maxCharge` on a quote), and
  resubmitting a run at a new price after a price change.
- Recovery hints for error codes the API does not use.

### Fixed

- A node with a spending limit submitted a paid task when the quote carried no amount it could read.
- Expired task outputs were treated as downloadable.

## 0.1.0 - 2026-12-09

- Initial public release of `comfyui-sparkray`.
- Exposes SparkRay's image, video, audio, chat, and LoRA models directly as ComfyUI custom nodes with live USD pricing badges.
