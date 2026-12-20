<div align="center">

# SparkRay for ComfyUI

**Seedance, Kling, Wan, MiniMax H3, Suno, GPT Image, Nano Banana and more AI models as ComfyUI nodes. No GPU, no model downloads.**

[Get an API key](https://sparkray.ai/console/keys) · [Setup guide](https://sparkray.ai/docs/comfyui) · [All models](https://sparkray.ai/models) · [Status](https://status.sparkray.ai)

[![Tests](https://github.com/sparkray-ai/comfyui-sparkray/actions/workflows/tests.yml/badge.svg)](https://github.com/sparkray-ai/comfyui-sparkray/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

</div>

---

**comfyui-sparkray** is a ComfyUI custom node pack that runs hosted [SparkRay](https://sparkray.ai) models
from inside your workflows. Each model is one node whose options come from that model's published
input schema, so the node offers exactly what the model accepts. Generation runs on SparkRay's
servers: you need an internet connection and an API key, not a graphics card or model weights.
Every run is paid in US dollars from a prepaid balance, is quoted before it is submitted, and is
only submitted when the quote is within the per-run limit you set.

<!-- stats:start -->
**191 model nodes** (102 video, 68 image, 21 audio) from 105 model families, plus 26 text models in one Chat node.
<!-- stats:end -->

## At a glance

| | |
| --- | --- |
| What it adds | One node per hosted model, a Chat node for text models, LoRA, Prompt Enhance and Task Result nodes |
| Inputs and outputs | Standard ComfyUI `IMAGE`, `MASK`, `VIDEO`, `AUDIO` and `STRING` |
| Hardware | None: models run on SparkRay, so it works on laptops, Macs and CPU-only machines |
| Dependencies | None beyond ComfyUI itself (Python 3.10+ and a ComfyUI with the V3 node API) |
| Pricing | Pay per run from a prepaid USD balance; the rate is shown on every node, the run is quoted first |
| New models | Picked up automatically: the node list is rebuilt from your account at each start |
| License | MIT |

## Install

From the source repository, into ComfyUI's `custom_nodes` folder:

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/sparkray-ai/comfyui-sparkray
```

Then restart ComfyUI. Prefer not to use git? Download the
[ZIP](https://github.com/sparkray-ai/comfyui-sparkray/archive/refs/heads/main.zip), unpack it into
`ComfyUI/custom_nodes`, and restart. There is nothing else to install. The pack is not in the Comfy
Registry or ComfyUI Manager yet; install it from the repository as shown.

## Quick start

1. **Add your key (free, read-only check).** Open **Settings > SparkRay > API key** and paste a key
   from [sparkray.ai/console/keys](https://sparkray.ai/console/keys). Saving it reads your balance,
   which costs nothing, and a notice shows it. Restart ComfyUI once so the node list comes from your
   account. On a server, set `SPARKRAY_API_KEY` in the environment instead.
2. **Get a price (free).** Open the **text-to-image** template (ComfyUI template browser, under
   **comfyui-sparkray**) or add any SparkRay model node, and press Run *before* setting a limit. The
   node gets a quote, shows it, for example `This run is quoted at $0.05. It was not submitted: set a
   spending limit first...`, and stops. Nothing is created and nothing is charged.
3. **Set your per-run limit.** In **Settings > SparkRay > Max cost per run (USD)** enter the most one
   node run may cost, or set `SPARKRAY_MAX_COST_PER_RUN`. There is no default: until you set one, no
   paid run is submitted.
4. **Run it (paid).** Press Run again. The node quotes the run, checks the quote against your limit,
   submits it, and shows its progress on the node:

   ```text
   Quoted $0.05, limit $1.00. Submitting...
   Reserved $0.05. Task sr_...
   Generating 6s. Reserved $0.05
   Done in 9s. Charged $0.05
   Task sr_...
   ```

   The images go to **Save Image**; the node's `task id` output carries the same task ID.

The other templates cover image to video, a chat model writing the prompt for an image model, text
to speech, and LoRA.

## Supported models

The offline menu includes December 2026 catalog additions. Some controls and prices only appear
after the live catalog loads, including advanced Suno editing options. Set an API key and restart
ComfyUI to load the current schemas and prices.

The node list follows the live SparkRay catalogue. At the time of this release:

<!-- models:start -->
### Video (102 nodes)

| Maker | Models |
| --- | --- |
| ByteDance | [Seedance 2.6](https://sparkray.ai/models/seedance-2-6), [Seedance 2.5](https://sparkray.ai/models/seedance-2-5), [Seedance 2.0 Mini](https://sparkray.ai/models/seedance-2-0-mini), [Seedance 2.0](https://sparkray.ai/models/seedance-2-0), [Seedance 2.0 Fast](https://sparkray.ai/models/seedance-2-0-fast), [Seedance 1.5 Pro](https://sparkray.ai/models/seedance-1-5-pro) |
| Meta | [Muse Video 2](https://sparkray.ai/models/meta-muse-video-2) |
| Alibaba | [Wan 2.7 Video](https://sparkray.ai/models/wan-2-7-video), [Wan 3.0 Prime](https://sparkray.ai/models/wan-3-0-prime), [Wan 3.0](https://sparkray.ai/models/wan-3-0), [Wan 3.0 Pro Prime](https://sparkray.ai/models/wan-3-0-pro-prime), [Wan 3.0 Pro](https://sparkray.ai/models/wan-3-0-pro), [HappyHorse 1.1](https://sparkray.ai/models/happyhorse-1-1), [Wan 2.6 Flash](https://sparkray.ai/models/wan-2-6-flash), [Wan 2.6](https://sparkray.ai/models/wan-2-6), [Wan 2.5](https://sparkray.ai/models/wan-2-5), [Wan 2.2 Animate](https://sparkray.ai/models/wan-2-2-animate), [Wan 2.2 LoRA](https://sparkray.ai/models/wan-2-2-lora), [Wan 2.2](https://sparkray.ai/models/wan-2-2) |
| MiniMax | [MiniMax H3 Singularity LoRA](https://sparkray.ai/models/minimax-h3-singularity-lora), [MiniMax H3 Max](https://sparkray.ai/models/minimax-h3-max), [MiniMax H3 LoRA](https://sparkray.ai/models/minimax-h3-lora), [MiniMax H3](https://sparkray.ai/models/minimax-h3) |
| Lightricks | [LTX 2.5](https://sparkray.ai/models/ltx-2-5), [LTX-2 19B](https://sparkray.ai/models/ltx-2-19b), [LTX-2 19B LoRA](https://sparkray.ai/models/ltx-2-19b-lora) |
| Kling | [Kling 3.0 Turbo](https://sparkray.ai/models/kling-3-0-turbo), [Kling O3](https://sparkray.ai/models/kling-o3), [Kling 3.0](https://sparkray.ai/models/kling-3-0), [Kling Avatar 2.0](https://sparkray.ai/models/kling-avatar-2-0), [Kling 2.6](https://sparkray.ai/models/kling-2-6), [Kling 2.5 Turbo](https://sparkray.ai/models/kling-2-5-turbo), [Kling 2.1 Master](https://sparkray.ai/models/kling-2-1-master), [Kling 2.1](https://sparkray.ai/models/kling-2-1) |
| Vidu | [Vidu Q3 Turbo](https://sparkray.ai/models/vidu-q3-turbo), [Vidu Q3](https://sparkray.ai/models/vidu-q3), [Vidu Q3 Pro](https://sparkray.ai/models/vidu-q3-pro) |
| Tencent | [HunyuanVideo 1.5](https://sparkray.ai/models/hunyuan-video-1-5) |
| SparkRay tools | [Video Character Swap](https://sparkray.ai/models/character-swap-v1), [Video Head Swap](https://sparkray.ai/models/head-swap-video-v1), [Video Face Swap](https://sparkray.ai/models/face-swap-video-v1), [Video Upscaler](https://sparkray.ai/models/video-upscaler-v1), [Talking Avatar](https://sparkray.ai/models/talking-avatar-v1), [Lip Sync](https://sparkray.ai/models/lip-sync-v1), [Video Sound Effects](https://sparkray.ai/models/foley-v1) |

### Image (68 nodes)

| Maker | Models |
| --- | --- |
| Meta | [Muse Image 2](https://sparkray.ai/models/meta-muse-image-2) |
| Alibaba | [Qwen Image 2.1](https://sparkray.ai/models/qwen-image-2-1), [Qwen Image 2.1 LoRA](https://sparkray.ai/models/qwen-image-2-1-lora), [Qwen Image 3.0 Pro](https://sparkray.ai/models/qwen-image-3-0-pro), [Qwen Image 3.0](https://sparkray.ai/models/qwen-image-3-0), [Wan 2.7 Pro](https://sparkray.ai/models/wan-2-7-pro), [Wan 2.7](https://sparkray.ai/models/wan-2-7), [Qwen Image 2](https://sparkray.ai/models/alibaba-qwen-image-2), [Z-Image Base LoRA](https://sparkray.ai/models/z-image-base-lora), [Qwen Image 2512 LoRA](https://sparkray.ai/models/qwen-image-2512-lora), [Z-Image](https://sparkray.ai/models/z-image), [Z-Image Turbo LoRA](https://sparkray.ai/models/z-image-turbo-lora) |
| ByteDance | [Seedream 5.0 Flash](https://sparkray.ai/models/seedream-5-0-flash), [Seedream 5.0 Pro](https://sparkray.ai/models/seedream-5-0-pro), [Seedream 5.0 Lite](https://sparkray.ai/models/seedream-5-0-lite), [Seedream 4.0](https://sparkray.ai/models/seedream-4-0) |
| OpenAI | [GPT Image 2.5 Sunburst](https://sparkray.ai/models/gpt-image-2-5-sunburst), [GPT Image 2.5 Flare](https://sparkray.ai/models/gpt-image-2-5-flare), [GPT Image 2](https://sparkray.ai/models/gpt-image-2) |
| MiniMax | [MiniMax H3 Image LoRA](https://sparkray.ai/models/minimax-h3-image-lora) |
| CircleStone Labs | [Anima Turbo](https://sparkray.ai/models/anima-turbo), [Anima Turbo LoRA](https://sparkray.ai/models/anima-turbo-lora) |
| Krea | [Krea 2 Large](https://sparkray.ai/models/krea-2-large), [Krea 2 Medium Turbo](https://sparkray.ai/models/krea-2-medium-turbo), [Krea 2 Medium](https://sparkray.ai/models/krea-2-medium) |
| Google | [Nano Banana 2](https://sparkray.ai/models/nano-banana-2), [Nano Banana Pro](https://sparkray.ai/models/nano-banana-pro) |
| J1B | [Jib Mix Qwen](https://sparkray.ai/models/jib-mix-qwen-image), [Jib Mix Qwen LoRA](https://sparkray.ai/models/jib-mix-qwen-image-lora) |
| Prefect | [Prefect Pony XL LoRA](https://sparkray.ai/models/prefect-pony-xl-lora), [Prefect Pony XL](https://sparkray.ai/models/prefect-pony-xl) |
| Neta.art Lab | [Neta Lumina](https://sparkray.ai/models/neta-lumina) |
| Black Forest Labs | [FLUX.1 Dev LoRA](https://sparkray.ai/models/flux-1-dev-lora) |
| SparkRay tools | [Face Swap Pro](https://sparkray.ai/models/face-swap-pro-v1), [Face Swap Plus](https://sparkray.ai/models/face-swap-v1-plus), [Celebrity Look-Alike](https://sparkray.ai/models/look-alike-v1), [Face Swap](https://sparkray.ai/models/face-swap-v1), [Head Swap](https://sparkray.ai/models/head-swap-v1), [Background Remover](https://sparkray.ai/models/background-remover-v1), [Image Upscaler](https://sparkray.ai/models/image-upscaler-v1), [Object Eraser](https://sparkray.ai/models/object-eraser-v1), [Image Expander](https://sparkray.ai/models/image-expander-v1) |

### Audio (21 nodes)

| Maker | Models |
| --- | --- |
| Suno | [Suno v6.1](https://sparkray.ai/models/suno-v6-1), [Suno v6.1 Wild](https://sparkray.ai/models/suno-v6-1-wild), [Suno v6 Mini](https://sparkray.ai/models/suno-v6-mini), [Suno v6 Wild](https://sparkray.ai/models/suno-v6-wild), [Suno v6](https://sparkray.ai/models/suno-v6) |
| Google | [Gemini 3.8 Flash-Lite TTS](https://sparkray.ai/models/gemini-3-8-flash-lite-tts), [Gemini 3.8 Flash TTS](https://sparkray.ai/models/gemini-3-8-flash-tts), [Gemini 2.5 Pro TTS](https://sparkray.ai/models/gemini-2-5-pro-tts) |
| HeartMuLa | [HeartMuLa Transcribe](https://sparkray.ai/models/heartmula-transcribe) |
| ByteDance | [Seed Audio 1.0](https://sparkray.ai/models/seed-audio-1-0), [Seed Speech 2.0](https://sparkray.ai/models/seed-speech-2-0) |
| MiniMax | [MiniMax Music 3.0](https://sparkray.ai/models/minimax-music-3-0), [MiniMax Speech 2.8 HD](https://sparkray.ai/models/minimax-speech-2-8-hd), [MiniMax Speech 2.8 Turbo](https://sparkray.ai/models/minimax-speech-2-8-turbo) |
| xAI | [Grok STT](https://sparkray.ai/models/grok-stt), [Grok TTS](https://sparkray.ai/models/grok-tts) |
| Alibaba | [Qwen3 TTS](https://sparkray.ai/models/qwen-3-tts) |
| Resemble AI | [Chatterbox](https://sparkray.ai/models/chatterbox-v1) |

### Text (26 models in the SparkRay Chat node)

Mistral Large 4.0, Claude Sonnet 5.5, Claude Opus 5.5, Grok 4.7, DeepSeek V4.1 Flash, GLM 5.3 Flash, GLM 5.3, DeepSeek V4 Pro, Gemini 3.7 Flash, Grok 4.6, DeepSeek V4 Flash, Claude Opus 5, Gemini 3.5 Flash-Lite, Kimi K3, Grok 4.5, Claude Sonnet 5, GLM 5.2, Claude Fable 5, Grok 4.3, Gemini 3.1 Pro Preview, Claude Sonnet 4.6, Claude Opus 4.6, Gemini 3 Flash Preview, Claude Opus 4.5, Claude Sonnet 4.5, Gemini 2.5 Flash.

Every node with its model ID and starting price: [MODELS.md](MODELS.md).
<!-- models:end -->

## How the nodes work

- **Inputs follow the model.** Dropdowns, sliders and switches mirror each model's schema. Image,
  video and audio inputs are sockets, uploaded for you when the node runs. Models that take several
  references grow a new socket every time you connect one.
- **Defaults are the model's own.** A dropdown set to `model default`, or a number set to `-1`,
  is left out of the request so the model decides.
- **Outputs are ordinary ComfyUI values.** Video nodes return `VIDEO` (and the last frame as `IMAGE`
  when `return_last_frame` is on), audio nodes return `AUDIO`, image nodes return `IMAGE`, and
  background removal also returns an `alpha` mask. Transcription returns `STRING`. Every model node
  also returns its `task id`.
- **SparkRay Prompt Enhance** rewrites a prompt for a chosen task, approach and optional look.
  It checks the current maximum USD reservation against your per-run limit before sending the
  paid rewrite. Connect the resulting text to a model node. Generation is billed separately.
- **SparkRay Task Result** takes a task ID and returns that task's images, video, audio and text. It
  waits for the task if it is still running. It only reads: it never starts a task and never charges.
- **SparkRay Chat** sends a prompt, optional system instructions and optional images to any text
  model on SparkRay and returns the answer as a `STRING`, ready to wire into another node's prompt.
- **SparkRay LoRA** adds a LoRA weights file to models with LoRA support. Chain several to stack
  them; each LoRA model accepts up to three.

## Spend safety

Every paid model node goes through the same steps: **quote** (free) → **check** → **create** (paid).

| Situation | What the node does |
| --- | --- |
| No per-run limit is set | Quotes the run, shows the price, stops. Nothing is created or charged. |
| The quote has no usable price (missing, zero or unreadable) | Stops. Nothing is created or charged. |
| SparkRay cannot price the run right now, or cannot be reached | Stops and asks you to try again. Nothing is created. |
| The quoted worst case is above your limit | Stops with the price and your limit. Nothing is created. |
| The quote is within your limit | Creates the task with `expectedCost` set to the quoted amount, and shows the amount reserved. |
| The price went up between the quote and the create | SparkRay refuses to create it; the node stops. It is never resent at a higher price. |
| The run finished | Shows `Charged $x` once the charge is final, `Held $x (not final)` before. |

- The worst case is the quoted amount, or the quote's maximum amount when a model reports one. Amounts
  are compared as exact decimals.
- A quote is an estimate for exactly the inputs on the node; it reserves nothing. The amount reserved
  when the task is created is shown on the node, and the final charge when the task is settled.
- The limit applies per node run. A workflow with several SparkRay nodes can spend up to the limit
  once per node.
- **SparkRay Chat** is billed per token and cannot be quoted in advance, so the per-run limit does not
  cover it. Its spend is bounded by its `max_tokens` setting, and a chat request is never resent
  automatically.
- **No surprise re-runs.** Seeds start on `fixed`, so queueing the same graph twice reuses ComfyUI's
  cached result and does not run (or bill) again. Switch **control after generate** to `randomize`
  for a new result on every run. Models that take no seed get a `seed` widget for this; it is never
  sent to the model and only decides whether the node runs again.

### Queueing again after an error

ComfyUI keeps a node's result while its inputs stay the same, and runs a node that failed again
when you queue it. The nodes use that:

- Each run sends an `Idempotency-Key`. Network retries of one create reuse it, so SparkRay never
  creates the same run twice.
- When it is unknown whether a task was created (a network error or server error on the create),
  or the wait was cut short (a timeout or Cancel), queueing the same node again with the same inputs
  sends the same request under the same key. SparkRay answers with the task it already has, and the
  node picks it up instead of paying for a second one.
- Changing any input (prompt, option, seed, connected file) is a new request with a new key.
- This memory lasts while ComfyUI runs. After a restart, use **SparkRay Task Result** with the task ID.

**Cancelling stops the wait, not the task.** A cancelled or timed-out run keeps going on SparkRay and
is billed normally. The node prints its task ID; get the result with **SparkRay Task Result**, or in
the console logs while the task's output is retained.

## Errors

Errors say what to do. The common ones:

| Message | What it means | What to do |
| --- | --- | --- |
| `No SparkRay key is set` | No key in Settings or the environment | Paste a key in Settings > SparkRay > API key, or set `SPARKRAY_API_KEY` and restart ComfyUI |
| `SparkRay did not accept the API key` | HTTP 401 | Copy a valid key from the console |
| `Your SparkRay balance is too low` | 402, insufficient balance | Top up in the console billing page |
| `A spend cap on this API key or workspace has been reached` | 402, key or workspace cap | Raise the cap on the key, or wait for a daily or monthly cap to reset |
| `This API key lacks the permission ...` | 403, the key lacks a capability | Edit the key's permissions; topping up does not help |
| `This API key is not allowed to use this model` | 403, model not allowed on the key | Allow the model on the key, or use another key |
| `Too many tasks are running on this account` | 429, too many active tasks | Wait for a running task to finish |
| `SparkRay is limiting the request rate` | 429, rate limit | Wait a moment, then queue again |
| `This model is temporarily unavailable` | 503 | Try again shortly, or pick another model |
| `This model does not support that combination of options` | 400, unsupported parameter | Change the option named in the message |

Reads and quotes are retried up to two times on network errors, 429 and 5xx answers, with backoff,
honouring `Retry-After` up to a minute. A create is retried the same way, always under its
idempotency key. A file upload whose transfer fails is restarted once. Every error from SparkRay
ends with `(request ID ...)`; send that ID to support.

The nodes poll a task until it finishes and do not use webhooks.

## LoRA files

**SparkRay LoRA** takes a direct public http(s) link to a `.safetensors` file. A repository name such
as `owner/repo` is not a link and is refused. The **lora** template comes ready to run with an
Apache-2.0 pixel-art LoRA for Z-Image Turbo (by tarn59 on Hugging Face); swap in your own link.

For a private or gated file on `huggingface.co`, turn on the node's `use_access_token` switch and set
`SPARKRAY_LORA_TOKEN` to your access token before starting ComfyUI. SparkRay then imports the file
with that token, sent only for that one download and never stored or saved in the workflow. A token
is accepted only for `huggingface.co` links: with any other host, the node refuses the run, and so
does SparkRay.

## Configuration

| Setting | Environment variable | Notes |
| --- | --- | --- |
| API key | `SPARKRAY_API_KEY` | The environment wins over the key saved in Settings |
| Max cost per run (USD) | `SPARKRAY_MAX_COST_PER_RUN` | Required for paid runs; the environment wins over Settings |
| Lock settings | `SPARKRAY_LOCK_SETTINGS=1` | Stops the key and the limit from being changed over HTTP |
| LoRA access token | `SPARKRAY_LORA_TOKEN` | Only for `huggingface.co` links, only with `use_access_token` on |
| Proxy | `HTTPS_PROXY` | Honoured for every request |

## FAQ

### How do I use Seedance in ComfyUI?

Install this pack, add your key and set a per-run limit, then add the **Seedance 2.5 · Image to
Video** node (or any other Seedance node), connect **Load Image** to its `image` input and **Save
Video** to its `video` output, write a prompt and run. Resolution, duration and audio are options on
the node. The same steps work for Kling, Wan, MiniMax H3, Vidu and LTX video models.

### Do I need a GPU or to download model weights?

No. The models run on SparkRay's servers, and the nodes only send inputs and receive results. A
laptop or a CPU-only machine is enough.

### How much does a run cost?

Each model has its own rate, shown on the node and on its page at
[sparkray.ai/models](https://sparkray.ai/models): image models are priced per image, video models per
second of output, speech per character, per second or per run. Each run is quoted before it is
submitted, and the node prints the final charge when the task is settled.

### Is my API key safe when I share a workflow or an image?

Yes. ComfyUI writes node settings into workflow files and into PNG metadata, so the key is never
a node setting. It lives in `user/sparkray/config.json` in your ComfyUI folder (readable by your
account only), or in the `SPARKRAY_API_KEY` environment variable. Download links for results are
short-lived and are never saved in workflows, node settings or logs.

### A model I saw on sparkray.ai is not in my node list

Restart ComfyUI. The node list is built from your account's catalogue when ComfyUI starts, so models
added since the last start appear after a restart. Without a key, the list bundled with this
release is used.

### Does it work with ComfyUI on a remote server or in the cloud?

Yes, as long as that machine can reach `api.sparkray.ai`. Set `SPARKRAY_API_KEY` and
`SPARKRAY_MAX_COST_PER_RUN` in its environment, or enter them in Settings from the browser.

ComfyUI has no login of its own: anyone who can reach its port (a LAN, `--listen`, a shared pod)
can use it, including the SparkRay settings. On a machine other people can reach, set the key and
the limit through the environment and also set `SPARKRAY_LOCK_SETTINGS=1`.

## Troubleshooting

| You see | What to do |
| --- | --- |
| `It was not submitted: set a spending limit first` | Set Settings > SparkRay > Max cost per run, or `SPARKRAY_MAX_COST_PER_RUN`. |
| `above your limit of $... per run` | Raise the limit, or pick cheaper options on the node. |
| `SparkRay returned no usable price` or `could not price this run` | Nothing was charged; run the node again in a moment. |
| `The price of this run went up` | Nothing was charged; run the node again to see the new price. |
| `It is not known whether SparkRay created the task` | Queue the run again without changing it; an existing task is picked up, not paid for twice. |
| `has not finished after ... seconds` | The task keeps running; use SparkRay Task Result with the task ID shown. |
| `output files are no longer available` | The task's output was purged or has expired; run it again to get new files. |
| A setting change says `SPARKRAY_MAX_COST_PER_RUN is set on the server` | The environment variable wins; change it there. |
| `a proxy or firewall ... may be intercepting the request` | Check that `HTTPS_PROXY`, if set, points at a working proxy. |

## Other ways to use SparkRay

- [Python SDK](https://github.com/sparkray-ai/sparkray-python), [TypeScript SDK](https://github.com/sparkray-ai/sparkray-sdk),
  [Go](https://github.com/sparkray-ai/sparkray-go), [PHP](https://github.com/sparkray-ai/sparkray-php) and
  [Java](https://github.com/sparkray-ai/sparkray-java) clients
- [CLI](https://github.com/sparkray-ai/sparkray-cli) for the terminal, and an [MCP server](https://github.com/sparkray-ai/sparkray-mcp) for AI assistants
- [Documentation](https://sparkray.ai/docs) and the [API reference](https://sparkray.ai/docs/api-reference)

## Development

The tests run offline against a local fake of the API and a small stub of ComfyUI's node API; they
need only `aiohttp` (which ComfyUI ships).

```bash
python -m venv .venv && . .venv/bin/activate
pip install aiohttp            # add pytest and ruff to use them
python -m unittest discover -s tests -t .
python -m pytest               # same suite
python scripts/render_docs.py  # rewrites the model lists in README.md and MODELS.md from the snapshot
```

`python scripts/update_snapshot.py` refreshes the bundled model list; it needs `SPARKRAY_API_KEY` and
network access, and is run by maintainers before a release.

## License

[MIT](LICENSE)

### Saved characters and reference prices

In **SparkRay Character (Cast)** enter a character ID or a unique exact name. Select a saved image by its zero-based index. Connect **image reference** to the Cast input on a compatible image or video node. Leave the corresponding image socket empty. Other outputs contain the ordered stable references and character metadata as JSON. The lookup is free and requires read access to the library.

**List** marks a public USD reference rate. Only published variants are shown. A live quote for your exact inputs determines whether the run fits your USD limit. Missing prices stay blank until a verified rate is available.
