# RIKSDO AI Platform

RIKSDO AI is the orchestration and inference API for models operated by RIKSDO. It exposes chat and multimodal worker interfaces while keeping model execution behind server-side endpoints.

## Current implementation

- Chat: Qwen3-0.6B through Transformers, loaded by the RIKSDO AI process. These are open pretrained weights; this repository does not claim RIKSDO trained a foundation model from scratch.
- Worker gateway: authenticated POST /v1/media/{modality} forwards work only to the configured RIKSDO-owned worker URL.
- Capabilities: GET /capabilities reports a modality as configured only when its RIKSDO worker URL is present, and reports health separately.
- Text-to-video: a new original RIKSDO Video v0 training and inference prototype is in [video-model](video-model/README.md). It starts from random weights and requires licensed training clips and GPU training before it can generate anything.
- The default RIKSDO-owned worker routes never silently fall back to Hugging Face or hosted demos. An explicitly configured optional Agnes cloud-video adapter is documented below; it uses the provider GPU, not RIKSDO-owned inference hardware.
- FFmpeg renderer: retained for basic editing/assembly only. It is not generative AI footage.


## Open-weight model selector and validator

The authenticated registry is available at `/v1/open-weights/models`. It currently lists:
- `wan21-t2v-1.3b` — Apache-2.0, 12 GiB conservative GPU gate, native 480p generation with a 720p-upscaled export. The persistent pipeline loads once per worker and generates 5-second segments.
- `wan22-ti2v-5b` — Apache-2.0, 24 GiB minimum VRAM, native 720p profile.

The selector chooses Wan2.1 for GPUs from 12 GiB up to (but not including) 24 GiB, and Wan2.2 when at least 24 GiB is available. Wan2.1's 720p file is upscaled from native 832x480 and should not be described as native 720p detail. Free Colab may offer a T4-class GPU around 15 GiB, but GPU availability and session lifetime are not guaranteed.

Selection is metadata-only and does not download weights, contact a hosted inference service, or claim that a model is installed. Submit the GPU's available VRAM to `POST /v1/open-weights/select`:

    {"available_vram_gib": 15, "modality": "text_to_video"}

Then validate the selected model against the configured RIKSDO-owned worker:

    {"model_id": "wan21-t2v-1.3b"}

Use `POST /v1/open-weights/validate`. The validator probes only `RIKSDO_VIDEO_WORKER_URL/health` (and its optional `RIKSDO_VIDEO_WORKER_URL_TOKEN`); clients cannot supply a URL. It checks exact model ID, worker ready state, CUDA availability, reported VRAM, and modality capability. A failed check means the model is rejected and generation must remain disabled.

These VRAM values are conservative catalog screening thresholds, not a guarantee of successful inference. Actual generation must still be benchmarked on the target GPU. The the current deployed Diffusers runner is not yet adapted to the official local-checkpoint profile in this registry; selection does not switch or install a runner automatically. Weights must be staged locally from the model's permitted distribution source; the selector does not use Hugging Face or any hosted inference API. Model downloads and inference remain on RIKSDO-controlled workers only. The registry is curated metadata, not a live license audit; review each upstream model license before redistribution or commercial use.

Run tests:

    cd ai-platform
    pip install -r requirements.txt -r test-requirements.txt
    pytest -q tests/test_open_weights.py

## RIKSDO Video v0

The new prototype is a small text-conditioned 3D diffusion denoiser trained from scratch. It includes a model architecture, training loop, video-to-dataset preparation utility, GPU worker container, inference API, and shape/tokenizer tests. Its first target is only 8 frames at 64x64 pixels. This is a research baseline, not a cinematic production model, and its hashed-token text conditioning is deliberately simple.

No trained checkpoint is included in Git. Until a checkpoint has been trained on a substantial, properly licensed video-caption dataset, the worker returns HTTP 503 rather than pretending a generated clip exists. The worker is synchronous v0 and keeps job state in memory; durable jobs and media storage are still required before production.

See [the model training guide](video-model/README.md) for dataset preparation, training, and worker startup.

## Model ownership and execution

RIKSDO controls its original model architecture, training code, checkpoint format, inference service, and API. The initial model is randomly initialized; it is not a renamed Hugging Face model. The optional Agnes adapter is a separate provider integration, not RIKSDO-owned model weights or inference. Building a useful RIKSDO-owned video model requires a suitable dataset, substantial GPU compute, repeated training, evaluation, and maintenance.

The current Android phone and free CPU-only Render service cannot train or run a cinematic video diffusion model. Do not claim real prompt-to-video is available until a trained self-hosted model worker is deployed and a real generation has been verified. The RIKSDO-owned worker path does not route prompts to external hosted inference. The optional Agnes endpoint is an explicit cloud-provider route and must be enabled with a server-side key.

## Separate Qwen chat worker

The lightweight Render gateway can proxy chat requests to a separately operated Qwen runtime without installing PyTorch or model weights on the gateway. Configure these two variables privately on the Render AI gateway:

- `RIKSDO_CHAT_WORKER_URL`: base HTTPS URL of the Qwen runtime.
- `RIKSDO_CHAT_WORKER_URL_TOKEN`: bearer token matching the Qwen runtime's server-side `RIKSDO_AI_API_KEY`.

The worker must run this repository's full `ai-platform/Dockerfile` image on suitable compute, with `RIKSDO_CHAT_ENABLED=true` and `RIKSDO_AI_API_KEY` set to the same private token. The gateway forwards the OpenAI-compatible chat request and checks the worker's `/health` endpoint for `model_loaded=true`. Do not expose the worker token in Android, Git, logs, or chat. The gateway's own `RIKSDO_CHAT_ENABLED=false` setting remains safe: a configured worker enables proxying without enabling local model loading on Render.

This change provides the gateway integration only. Chat remains unavailable until a real Qwen worker is deployed, its model finishes loading, and the capability health reports healthy. A free Colab session or quick tunnel is temporary and is not a reliable always-on production worker.

## Render deployment

The Render Blueprint includes a CPU-only RIKSDO gateway and backend. The separate video worker Dockerfile requires a CUDA-capable GPU host and persistent storage. Do not deploy it to the existing CPU-only Render service. Sync the Blueprint in Render after pushing to main; a GitHub commit alone does not prove deployment.

## RIKSDO worker contract

Configure a RIKSDO-controlled worker URL per modality:

| Modality | Environment variable |
|---|---|
| Image understanding | RIKSDO_VISION_WORKER_URL |
| Speech recognition | RIKSDO_STT_WORKER_URL |
| Natural text-to-speech | RIKSDO_TTS_WORKER_URL |
| Text-to-video | RIKSDO_VIDEO_WORKER_URL |
| Image-to-video | RIKSDO_IMAGE_VIDEO_WORKER_URL |

Each worker must expose GET /health and POST /v1/generate. For long-running generation, return a stable job_id and expose GET /v1/jobs/{job_id}. The gateway forwards an optional worker token from the matching URL variable suffixed with _TOKEN. Keep worker URLs and tokens server-side.

Without a configured worker, the API returns HTTP 503 rather than generating a fake video. Job state is owned by the worker and queried through the gateway. Use durable storage for generated media.

## Existing gateway tests

    python -m pip install -r test-requirements.txt
    pytest -q

The gateway tests use a fake chat engine and do not download model weights or require a GPU. The new video-model tests require the video-model dependencies and run with:

    cd ai-platform/video-model
    pip install -r requirements.txt
    pytest -q tests


## Cloud GPU video API (fal.ai / Wan 2.7)

RIKSDO also provides an optional server-side adapter for a remote video-generation GPU provider. This does not make the RIKSDO host a GPU server: the provider performs inference on its own GPUs, while RIKSDO authenticates the app, submits jobs, and exposes normalized job status.

Configure `FAL_KEY` as a server-side secret in the AI service environment. Never put this key in Android code, Git, or API responses. The adapter uses fal.ai's `fal-ai/wan/v2.7/text-to-video` queue endpoint. Agnes is no longer used as a fallback.

- `POST /v1/gpu/video/generate` — accepts `prompt`, `duration` (2–15), `resolution` (720p/1080p), `aspect_ratio`, and `cost_acknowledged=true`. Returns a fal queue `job_id` and initial status. The API refuses generation unless the current model price is successfully retrieved and cost acknowledgement is explicit.
- `GET /v1/gpu/video/provider-status` — verifies key access and current model pricing without submitting a generation request. It does not claim queue capacity.\n- `GET /v1/gpu/video/jobs/{job_id}` — polls fal status and returns the generated `video_url` when complete.
- Both routes require the normal RIKSDO `Authorization: Bearer RIKSDO_AI_API_KEY` header.

Example request:

    curl -X POST "$RIKSDO_AI_BASE_URL/v1/gpu/video/generate" \
      -H "Authorization: Bearer $RIKSDO_AI_API_KEY" \
      -H "Content-Type: application/json" \
      -d '{"prompt":"A photorealistic cinematic aerial shot over a misty mountain valley at sunrise","seconds":5,"aspect_ratio":"16:9"}'

First inspect the price using GET /v1/gpu/video/provider-status. Only send the generation request after the user has reviewed the returned estimate and explicitly approved the cost.\n\nThen poll:

    curl "$RIKSDO_AI_BASE_URL/v1/gpu/video/jobs/PROVIDER_VIDEO_ID" \
      -H "Authorization: Bearer $RIKSDO_AI_API_KEY"

Wan 2.7 supports 720p/1080p and 2–15 second clips. fal uses prepaid credits and bills for successful outputs; rates can change. No generation request is sent by provider-status. See https://fal.ai/models/fal-ai/wan/v2.7/text-to-video/api and https://fal.ai/docs/documentation/model-apis/pricing.
