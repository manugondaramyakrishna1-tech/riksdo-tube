import asyncio
import logging
import os
import re
import shutil
from pathlib import Path
import secrets
import time
import uuid
from typing import Protocol

import httpx
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from .audio_service import AUDIO_DEFAULTS, detect_input_language, generate_narration, get_audio_file

from .capabilities import WORKERS, all_capabilities, worker_url
from .engine import QwenChatEngine
from .schemas import ChatCompletionRequest, MediaTaskRequest
from .open_weights import list_models, select_model, validate_worker
from . import huggingface_video

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("riksdo.ai")
MODEL_ID = os.getenv("RIKSDO_MODEL_ID", "Qwen/Qwen3-0.6B")
WORKER_TIMEOUT_SECONDS = float(os.getenv("RIKSDO_WORKER_TIMEOUT_SECONDS", "30"))
MODALITY_TIMEOUT_DEFAULTS = {
    "vision": 120,
    "speech_to_text": 300,
    "text_to_speech": 180,
    "text_to_video": 900,
    "image_to_video": 900,
}

def use_hf_spaces_video() -> bool:
    provider = os.getenv("RIKSDO_VIDEO_PROVIDER", "").strip().lower()
    return provider == "hf_spaces" or bool(os.getenv("HF_TOKEN", "").strip())


def worker_timeout_seconds(modality: str) -> float:
    """Resolve a per-modality timeout, falling back to the global setting."""
    env_name = f"RIKSDO_{modality.upper()}_WORKER_TIMEOUT_SECONDS"
    default = MODALITY_TIMEOUT_DEFAULTS.get(modality, WORKER_TIMEOUT_SECONDS)
    configured = os.getenv(env_name)
    return max(1.0, float(configured)) if configured else max(1.0, float(default))

class ChatEngine(Protocol):
    model_id: str
    loaded: bool
    def generate(self, messages: list[dict[str, str]], max_tokens: int, temperature: float) -> str: ...



def rewrite_media_output_url(modality: str, payload: dict) -> dict:
    output = payload.get("video_url") or payload.get("output_url")
    if isinstance(output, str) and output.startswith("/outputs/"):
        filename = output.rsplit("/", 1)[-1]
        if re.fullmatch(r"[A-Za-z0-9_-]{1,128}\.mp4", filename):
            payload["video_url"] = f"/v1/media/{modality}/outputs/{filename}"
    return payload

def create_app(engine: ChatEngine | None = None, api_key: str | None = None) -> FastAPI:
    app = FastAPI(title="RIKSDO AI Platform", version="0.2.0", description="Modular self-hosted AI gateway for chat and independently hosted multimodal model workers.")
    app.state.engine = engine or QwenChatEngine(MODEL_ID)
    app.state.api_key = api_key if api_key is not None else os.getenv("RIKSDO_AI_API_KEY", "")
    app.state.chat_enabled = os.getenv("RIKSDO_CHAT_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
    app.state.chat_worker_url = os.getenv("RIKSDO_CHAT_WORKER_URL", "").strip()
    app.state.chat_worker_token = os.getenv("RIKSDO_CHAT_WORKER_URL_TOKEN", "").strip()

    def authorize(request: Request, allow_anonymous_video_test: bool = False) -> None:
        # Temporary, explicitly opt-in test mode for the self-hosted text-to-video path.
        # Keep disabled by default; worker-to-worker authentication remains separate.
        anonymous_video_test = os.getenv("RIKSDO_ALLOW_ANONYMOUS_VIDEO_TEST", "").strip().lower() in {"1", "true", "yes", "on"}
        if allow_anonymous_video_test and anonymous_video_test:
            return
        configured_key = request.app.state.api_key
        if not configured_key:
            raise HTTPException(status_code=503, detail="AI inference is disabled until RIKSDO_AI_API_KEY is configured")
        supplied_key = request.headers.get("Authorization", "")
        if not secrets.compare_digest(supplied_key, f"Bearer {configured_key}"):
            raise HTTPException(status_code=401, detail="Invalid or missing bearer token")

    @app.get("/health")
    async def health(request: Request):
        active = request.app.state.engine
        return {"status": "ok", "service": "riksdo-ai", "model": active.model_id, "model_loaded": active.loaded}

    @app.get("/v1/models")
    async def models(request: Request):
        active = request.app.state.engine
        return {"object": "list", "data": [{"id": active.model_id, "object": "model", "owned_by": "open-weight", "permission": []}]}

    @app.get("/capabilities")
    async def capabilities(request: Request):
        payload = all_capabilities(bool(request.app.state.api_key) and (request.app.state.chat_enabled or bool(request.app.state.chat_worker_url)))
        if request.app.state.chat_worker_url:
            payload["chat"]["worker_configured"] = bool(request.app.state.chat_worker_token)
            payload["chat"]["health"] = "not_configured" if not request.app.state.chat_worker_token else "unknown"
        async with httpx.AsyncClient(timeout=min(WORKER_TIMEOUT_SECONDS, 3.0)) as client:
            if request.app.state.chat_worker_url and request.app.state.chat_worker_token:
                headers = {"Authorization": f"Bearer {request.app.state.chat_worker_token}"}
                try:
                    chat_response = await client.get(f"{request.app.state.chat_worker_url.rstrip('/')}/health", headers=headers)
                    if chat_response.is_success:
                        chat_health = chat_response.json()
                        payload["chat"]["health"] = "healthy" if chat_health.get("model_loaded") is True or chat_health.get("status") == "ready" else "not_ready"
                    else:
                        payload["chat"]["health"] = "unhealthy"
                except (httpx.HTTPError, ValueError):
                    payload["chat"]["health"] = "unreachable"
            async def probe(modality: str):
                if modality == "text_to_video" and use_hf_spaces_video():
                    token = os.getenv("HF_TOKEN", "").strip()
                    if not token:
                        payload[modality]["health"] = "not_configured"
                        return
                    headers = {"Authorization": f"Bearer {token}"}
                    spaces = [
                        "https://black-forest-labs-flux-1-schnell.hf.space",
                        "https://ysharma-wan2-1-fast.hf.space",
                    ]
                    try:
                        checks = await asyncio.gather(*(client.get(f"{space}/config", headers=headers) for space in spaces))
                        payload[modality]["health"] = "healthy" if all(item.is_success for item in checks) else "unreachable"
                    except httpx.HTTPError:
                        payload[modality]["health"] = "unreachable"
                    return
                config = WORKERS[modality]
                target = worker_url(modality)
                if not target:
                    payload[modality]["health"] = "not_configured"
                    return
                token = os.getenv(f"{config['env']}_TOKEN", "").strip()
                headers = {"Authorization": f"Bearer {token}"} if token else {}
                try:
                    response = await client.get(f"{target.rstrip('/')}/health", headers=headers)
                    if not response.is_success:
                        payload[modality]["health"] = "unhealthy"
                    else:
                        health_body = response.json()
                        payload[modality]["health"] = "healthy" if health_body.get("status") == "ready" else "not_ready"
                except httpx.HTTPError:
                    payload[modality]["health"] = "unreachable"
            await asyncio.gather(*(probe(modality) for modality in WORKERS))
        return payload

    @app.post("/v1/chat/completions")
    async def chat(body: ChatCompletionRequest, request: Request):
        authorize(request)
        active = request.app.state.engine
        if body.model not in (active.model_id, "riksdo-chat"):
            raise HTTPException(status_code=400, detail=f"Unsupported model. Use {active.model_id}.")
        if request.app.state.chat_worker_url:
            if not request.app.state.chat_worker_token:
                raise HTTPException(status_code=503, detail="Qwen chat worker token is not configured")
            headers = {"Authorization": f"Bearer {request.app.state.chat_worker_token}"}
            try:
                async with httpx.AsyncClient(timeout=120.0) as client:
                    upstream = await client.post(
                        f"{request.app.state.chat_worker_url.rstrip('/')}/v1/chat/completions",
                        json=body.model_dump(),
                        headers=headers,
                    )
                    upstream.raise_for_status()
                    return upstream.json()
            except httpx.TimeoutException as exc:
                raise HTTPException(status_code=504, detail="Qwen chat worker timed out") from exc
            except httpx.HTTPStatusError as exc:
                logger.warning("Qwen chat worker returned HTTP %s", exc.response.status_code)
                raise HTTPException(status_code=502, detail="Qwen chat worker rejected or failed the request") from exc
            except (httpx.HTTPError, ValueError) as exc:
                logger.exception("Qwen chat worker request failed")
                raise HTTPException(status_code=503, detail="Qwen chat worker is unreachable or returned invalid JSON") from exc
        if not request.app.state.chat_enabled:
            raise HTTPException(status_code=503, detail="Chat inference is disabled; connect a Qwen chat worker")
        messages = [{"role": item.role, "content": item.content} for item in body.messages]
        try:
            answer = await asyncio.to_thread(active.generate, messages, body.max_tokens, body.temperature)
        except Exception as exc:
            logger.exception("Local model inference failed")
            raise HTTPException(status_code=503, detail="Local model is unavailable. Check model download, memory and GPU configuration.") from exc
        return {"id": f"chatcmpl-{uuid.uuid4().hex}", "object": "chat.completion", "created": int(time.time()), "model": active.model_id, "choices": [{"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}]}

    @app.post("/v1/media/{modality}")
    async def run_media_task(modality: str, body: MediaTaskRequest, request: Request, background_tasks: BackgroundTasks):
        authorize(request, allow_anonymous_video_test=(modality == "text_to_video"))
        if modality == "text_to_video" and use_hf_spaces_video():
            try:
                return huggingface_video.submit_text_to_video(body.prompt or "", background_tasks, body.options)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
        worker_config = WORKERS.get(modality)
        if worker_config is None:
            raise HTTPException(status_code=404, detail="Unknown AI modality")
        target = worker_url(modality)
        if not target:
            raise HTTPException(status_code=503, detail=f"{modality} model worker is not connected. Configure {worker_config['env']} to enable it.")
        worker_token = os.getenv(f"{worker_config['env']}_TOKEN", "").strip()
        headers = {"Authorization": f"Bearer {worker_token}"} if worker_token else {}
        try:
            async with httpx.AsyncClient(timeout=worker_timeout_seconds(modality)) as client:
                result = await client.post(f"{target.rstrip('/')}/v1/generate", json={"modality": modality, **body.model_dump()}, headers=headers)
                result.raise_for_status()
                return rewrite_media_output_url(modality, result.json())
        except httpx.TimeoutException as exc:
            raise HTTPException(status_code=504, detail=f"{modality} worker timed out") from exc
        except httpx.HTTPStatusError as exc:
            logger.warning("%s worker returned HTTP %s", modality, exc.response.status_code)
            raise HTTPException(status_code=502, detail=f"{modality} worker rejected or failed the task") from exc
        except (httpx.HTTPError, ValueError) as exc:
            logger.exception("%s worker request failed", modality)
            raise HTTPException(status_code=503, detail=f"{modality} worker is unreachable or returned invalid JSON") from exc

    @app.get("/v1/media/{modality}/jobs/{job_id}")
    async def media_job_status(modality: str, job_id: str, request: Request):
        authorize(request, allow_anonymous_video_test=(modality == "text_to_video"))
        if modality == "text_to_video" and use_hf_spaces_video():
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
                raise HTTPException(status_code=400, detail="Invalid job ID")
            result = huggingface_video.get_job(job_id)
            if result is None:
                raise HTTPException(status_code=404, detail="Video job was not found")
            return rewrite_media_output_url(modality, result)
        worker_config = WORKERS.get(modality)
        if worker_config is None:
            raise HTTPException(status_code=404, detail="Unknown AI modality")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
            raise HTTPException(status_code=400, detail="Invalid worker job ID")
        target = worker_url(modality)
        if not target:
            raise HTTPException(status_code=503, detail=f"{modality} model worker is not connected")
        worker_token = os.getenv(f"{worker_config['env']}_TOKEN", "").strip()
        headers = {"Authorization": f"Bearer {worker_token}"} if worker_token else {}
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(f"{target.rstrip('/')}/v1/jobs/{job_id}", headers=headers)
                response.raise_for_status()
                return rewrite_media_output_url(modality, response.json())
        except httpx.TimeoutException as exc:
            raise HTTPException(status_code=504, detail=f"{modality} worker status request timed out") from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise HTTPException(status_code=404, detail="Worker job was not found") from exc
            logger.warning("%s worker status returned HTTP %s", modality, exc.response.status_code)
            raise HTTPException(status_code=502, detail=f"{modality} worker could not return job status") from exc
        except (httpx.HTTPError, ValueError) as exc:
            logger.exception("%s worker status request failed", modality)
            raise HTTPException(status_code=503, detail=f"{modality} worker is unreachable or returned invalid JSON") from exc


    @app.get("/v1/media/{modality}/outputs/{filename}")
    async def media_output(modality: str, filename: str, request: Request):
        authorize(request, allow_anonymous_video_test=(modality == "text_to_video"))
        if modality == "text_to_video" and use_hf_spaces_video():
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}\.mp4", filename):
                raise HTTPException(status_code=400, detail="Invalid video filename")
            output = huggingface_video.get_output(filename)
            if output is None:
                raise HTTPException(status_code=404, detail="Generated video is not available")
            return FileResponse(output, media_type="video/mp4", filename=filename)
        worker_config = WORKERS.get(modality)
        if worker_config is None or modality not in {"text_to_video", "image_to_video"}:
            raise HTTPException(status_code=404, detail="Unknown video modality")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}\.mp4", filename):
            raise HTTPException(status_code=400, detail="Invalid video filename")
        target = worker_url(modality)
        if not target:
            raise HTTPException(status_code=503, detail="Video model worker is not connected")
        worker_token = os.getenv(f"{worker_config['env']}_TOKEN", "").strip()
        headers = {"Authorization": f"Bearer {worker_token}"} if worker_token else {}
        client = httpx.AsyncClient(timeout=None)
        try:
            upstream_request = client.build_request(
                "GET", f"{target.rstrip('/')}/outputs/{filename}", headers=headers
            )
            upstream = await client.send(upstream_request, stream=True)
            if upstream.status_code == 404:
                await upstream.aclose()
                await client.aclose()
                raise HTTPException(status_code=404, detail="Generated video was not found on the worker")
            if not upstream.is_success:
                await upstream.aclose()
                await client.aclose()
                raise HTTPException(status_code=502, detail="Video worker could not stream the generated file")
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            await client.aclose()
            raise HTTPException(status_code=503, detail="Video worker output is unreachable") from exc

        async def stream_video():
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        headers_out = {"Content-Disposition": f'inline; filename="{filename}"'}
        if upstream.headers.get("content-length"):
            headers_out["Content-Length"] = upstream.headers["content-length"]
        return StreamingResponse(
            stream_video(),
            media_type=upstream.headers.get("content-type", "video/mp4"),
            headers=headers_out,
        )

    @app.get("/v1/audio/settings")
    async def audio_settings(request: Request):
        authorize(request)
        return {
            "defaults": AUDIO_DEFAULTS,
            "supported_languages": ["Auto", "English", "Telugu", "Both"],
            "voice_gender": ["Female", "Male"],
            "music_styles": ["Cinematic", "Relaxing", "None"],
            "subtitles": [True, False],
            "provider": "edge-tts",
            "provider_type": "online_no_api_key",
            "limitations": [
                "Auto mode selects English or Telugu narration from the dominant script of the supplied text.",
                "Both-language mode requires separate English and Telugu scripts; automatic translation is not performed.",
                "Cinematic background music is a selected setting only; a licensed music track must be supplied before mixing."
            ]
        }

    @app.post("/v1/audio/narration")
    async def audio_narration(request: Request):
        authorize(request)
        try:
            body = await request.json()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=422, detail="Request body must be a JSON object")
        language = str(body.get("language", AUDIO_DEFAULTS["language"])).strip()
        gender = str(body.get("voice", AUDIO_DEFAULTS["voice"])).strip()
        subtitles = body.get("subtitles", AUDIO_DEFAULTS["subtitles"])
        music_style = str(body.get("music_style", AUDIO_DEFAULTS["music_style"])).strip()
        if language not in {"Auto", "English", "Telugu", "Both"}:
            raise HTTPException(status_code=422, detail="language must be Auto, English, Telugu or Both")
        if gender not in {"Female", "Male"}:
            raise HTTPException(status_code=422, detail="voice must be Female or Male")
        if music_style not in {"Cinematic", "Relaxing", "None"}:
            raise HTTPException(status_code=422, detail="Unsupported music_style")
        if not isinstance(subtitles, bool):
            raise HTTPException(status_code=422, detail="subtitles must be true or false")

        scripts = {}
        detected_language = None
        if language == "Auto":
            value = body.get("text", body.get("input_text"))
            if not isinstance(value, str) or not value.strip():
                raise HTTPException(status_code=422, detail="text is required when language is Auto")
            if len(value) > 12000:
                raise HTTPException(status_code=422, detail="text exceeds 12000 characters")
            detected_language = detect_input_language(value)
            scripts[detected_language] = value.strip()
        else:
            supplied = {
                "English": body.get("english_text"),
                "Telugu": body.get("telugu_text")
            }
            if language == "Both":
                required = ["English", "Telugu"]
            else:
                required = [language]
                if not isinstance(supplied[language], str):
                    supplied[language] = body.get("text", body.get("input_text"))
            for lang in required:
                value = supplied[lang]
                if not isinstance(value, str) or not value.strip():
                    raise HTTPException(status_code=422, detail=f"{lang.lower()}_text is required for {language} narration")
                if len(value) > 12000:
                    raise HTTPException(status_code=422, detail=f"{lang.lower()}_text exceeds 12000 characters")
                scripts[lang] = value.strip()

        try:
            result = await generate_narration(
                scripts=scripts,
                voice_gender=gender,
                subtitles=subtitles
            )
            return {
                "status": "completed",
                "settings": {
                    "language": language,
                    "detected_language": detected_language,
                    "voice": gender,
                    "music_style": music_style,
                    "subtitles": subtitles
                },
                "tracks": result,
                "music_status": "not_mixed_track_required" if music_style != "None" else "disabled",
                "note": "Cinematic music is selected but no music file is bundled. Supply a licensed track to mix it into the final video."
            }
        except RuntimeError as exc:
            logger.exception("Narration generation failed")
            raise HTTPException(status_code=503, detail="Online speech service is unavailable; retry later.") from exc

    @app.get("/v1/audio/files/{file_id}")
    async def audio_file(file_id: str, request: Request):
        authorize(request)
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", file_id):
            raise HTTPException(status_code=400, detail="Invalid audio file ID")
        item = get_audio_file(file_id)
        if not item:
            raise HTTPException(status_code=404, detail="Audio file not found; generated files are temporary")
        return FileResponse(item["path"], media_type=item["media_type"], filename=item["filename"])


    @app.post("/v1/video/export")
    async def export_video(
        request: Request,
        video_file: UploadFile = File(...),
        audio_file_id: str = Form(...),
        subtitle_file_id: str | None = Form(None),
    ):
        """Mux an uploaded MP4 with a RIKSDO-generated narration track and optional burned-in SRT."""
        authorize(request)
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", audio_file_id):
            raise HTTPException(status_code=400, detail="Invalid audio file ID")
        audio_item = get_audio_file(audio_file_id)
        if not audio_item or audio_item.get("media_type") != "audio/mpeg":
            raise HTTPException(status_code=404, detail="Narration MP3 not found; generate it again before export")
        subtitle_item = None
        if subtitle_file_id:
            if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", subtitle_file_id):
                raise HTTPException(status_code=400, detail="Invalid subtitle file ID")
            subtitle_item = get_audio_file(subtitle_file_id)
            if not subtitle_item or subtitle_item.get("media_type") != "application/x-subrip":
                raise HTTPException(status_code=404, detail="Subtitle file not found; generate narration with subtitles enabled")

        if not video_file.filename or not video_file.filename.lower().endswith(".mp4"):
            raise HTTPException(status_code=415, detail="Upload an MP4 video file")
        if video_file.content_type not in {"video/mp4", "application/octet-stream"}:
            raise HTTPException(status_code=415, detail="Video upload must be MP4")

        export_dir = Path("/tmp/riksdo-exports") / uuid.uuid4().hex
        export_dir.mkdir(parents=True, exist_ok=False)
        source_path = export_dir / "source.mp4"
        output_path = export_dir / "riksdo-final.mp4"
        try:
            total = 0
            with source_path.open("wb") as target_file:
                while True:
                    chunk = await video_file.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 200 * 1024 * 1024:
                        raise HTTPException(status_code=413, detail="Video exceeds the 200 MB export limit")
                    target_file.write(chunk)
            if total == 0:
                raise HTTPException(status_code=400, detail="Uploaded video is empty")

            command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                       "-stream_loop", "-1", "-i", str(source_path),
                       "-i", audio_item["path"]]
            if subtitle_item:
                subtitle_path = export_dir / "captions.srt"
                shutil.copyfile(subtitle_item["path"], subtitle_path)
                command += ["-vf", f"subtitles={subtitle_path}"]
            command += ["-map", "0:v:0", "-map", "1:a:0",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                        "-shortest", "-movflags", "+faststart", str(output_path)]
            try:
                process = await asyncio.create_subprocess_exec(
                    *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                )
                _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=240)
            except asyncio.TimeoutError as exc:
                process.kill()
                await process.communicate()
                raise HTTPException(status_code=504, detail="MP4 export timed out; try a shorter video") from exc
            if process.returncode != 0 or not output_path.is_file() or output_path.stat().st_size == 0:
                logger.error("FFmpeg export failed: %s", stderr.decode("utf-8", errors="replace")[-3000:])
                raise HTTPException(status_code=500, detail="Could not create MP4; check that the uploaded file is a valid MP4")
            from starlette.background import BackgroundTask
            return FileResponse(
                output_path,
                media_type="video/mp4",
                filename="riksdo-final.mp4",
                background=BackgroundTask(shutil.rmtree, export_dir, ignore_errors=True),
            )
        except Exception:
            shutil.rmtree(export_dir, ignore_errors=True)
            raise
        finally:
            await video_file.close()

    @app.get("/v1/open-weights/models")
    async def open_weight_models(request: Request):
        authorize(request)
        return {"object": "list", "data": list_models("text_to_video"), "source": "RIKSDO_STATIC_CATALOG", "inference": "self_hosted_only"}

    @app.post("/v1/open-weights/select")
    async def open_weight_select(request: Request):
        authorize(request)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Request body must be a JSON object")
            vram = float(body.get("available_vram_gib", 0))
            if not 0 <= vram <= 1024:
                raise ValueError("available_vram_gib must be between 0 and 1024")
            selected = select_model(vram, str(body.get("modality", "text_to_video")),
                                    body.get("preferred_model"))
            return {**selected, "validation_required": True,
                    "validation_endpoint": "/v1/open-weights/validate"}
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/v1/open-weights/validate")
    async def open_weight_validate(request: Request):
        authorize(request)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Request body must be a JSON object")
            model_id = str(body.get("model_id", ""))
            # Only the configured RIKSDO worker is probed; clients cannot supply URLs.
            target = worker_url("text_to_video")
            if not target:
                return {"valid": False, "status": "worker_not_configured",
                        "model": model_id,
                        "reason": "No RIKSDO-owned video worker is connected. No external provider is used."}
            config = WORKERS["text_to_video"]
            token = os.getenv(f"{config['env']}_TOKEN", "").strip()
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            async with httpx.AsyncClient(timeout=8.0) as client:
                response = await client.get(f"{target.rstrip('/')}/health", headers=headers)
                if not response.is_success:
                    return {"valid": False, "status": "worker_unhealthy",
                            "http_status": response.status_code,
                            "reason": "Configured RIKSDO worker health check failed."}
                result = validate_worker(model_id, response.json())
                result["worker_url_configured"] = True
                return result
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail="Invalid validation request") from exc
        except httpx.HTTPError as exc:
            logger.warning("Open-weight worker validation failed: %s", exc)
            return {"valid": False, "status": "worker_unreachable",
                    "reason": "Configured RIKSDO worker could not be reached."}

    @app.get("/v1/gpu/video/provider-status")
    async def cloud_gpu_video_provider_status(request: Request):
        authorize(request)
        return {
            "provider": None,
            "configured": False,
            "ready": False,
            "generation_enabled": False,
            "policy": "zero_cost_only",
            "message": "Cloud video providers that may charge money are disabled. RIKSDO will not submit paid generation jobs.",
        }

    @app.post("/v1/gpu/video/generate")
    async def cloud_gpu_video_generate(request: Request):
        authorize(request)
        raise HTTPException(
            status_code=503,
            detail="Paid cloud video generation is disabled by RIKSDO's zero-cost policy. No provider request was sent. A connected free GPU worker is required.",
        )

    @app.get("/v1/gpu/video/jobs/{video_id}")
    async def cloud_gpu_video_status(video_id: str, request: Request):
        authorize(request)
        raise HTTPException(
            status_code=410,
            detail="Cloud-provider video jobs are disabled under the zero-cost policy.",
        )

    @app.exception_handler(Exception)
    async def unexpected_error(_request: Request, exc: Exception):
        logger.exception("Unhandled AI platform error", exc_info=exc)
        return JSONResponse(status_code=500, content={"detail": "Internal AI platform error"})
    return app

app = create_app()
