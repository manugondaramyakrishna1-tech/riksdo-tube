"""API contract tests for the RIKSDO AI gateway."""

from fastapi.testclient import TestClient
from app.main import create_app

class FakeEngine:
    model_id = "Qwen/Qwen3-0.6B"
    loaded = True
    def generate(self, messages, max_tokens, temperature):
        assert messages[-1]["role"] == "user"
        assert max_tokens > 0
        return "Hello from the RIKSDO test engine."

API_KEY = "test-riksdo-secret"
client = TestClient(create_app(FakeEngine(), api_key=API_KEY))
AUTH = {"Authorization": f"Bearer {API_KEY}"}

def test_health_does_not_require_model_download():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["service"] == "riksdo-ai"
    assert response.json()["model_loaded"] is True

def test_models_lists_only_configured_chat_model():
    response = client.get("/v1/models")
    assert response.status_code == 200
    assert response.json()["data"][0]["id"] == "Qwen/Qwen3-0.6B"

def test_chat_completion_openai_compatible_shape():
    response = client.post("/v1/chat/completions", headers=AUTH, json={"model": "riksdo-chat", "messages": [{"role": "user", "content": "Hello"}], "max_tokens": 32})
    assert response.status_code == 200
    payload = response.json()
    assert payload["object"] == "chat.completion"
    assert payload["choices"][0]["message"]["content"].startswith("Hello from the RIKSDO")

def test_unknown_model_is_rejected():
    response = client.post("/v1/chat/completions", headers=AUTH, json={"model": "unknown-model", "messages": [{"role": "user", "content": "Hello"}]})
    assert response.status_code == 400

def test_empty_messages_are_rejected():
    assert client.post("/v1/chat/completions", headers=AUTH, json={"messages": []}).status_code == 422

def test_streaming_is_explicitly_rejected():
    response = client.post("/v1/chat/completions", headers=AUTH, json={"messages": [{"role": "user", "content": "Hello"}], "stream": True})
    assert response.status_code == 422

def test_capabilities_are_truthful_and_worker_driven(monkeypatch):
    class HealthyResponse:
        is_success = True
        def json(self):
            return {"status": "ready"}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, *args, **kwargs):
            return HealthyResponse()

    monkeypatch.setattr("app.main.httpx.AsyncClient", FakeAsyncClient)
    monkeypatch.delenv("RIKSDO_VIDEO_WORKER_URL", raising=False)
    payload = client.get("/capabilities").json()
    assert payload["chat"]["status"] == "configured"
    assert payload["text_to_video"]["status"] == "unavailable"
    assert payload["text_to_video"]["worker_configured"] is False
    monkeypatch.setenv("RIKSDO_VIDEO_WORKER_URL", "http://video-worker:8080")
    payload = client.get("/capabilities").json()
    assert payload["text_to_video"]["status"] == "configured"
    assert payload["text_to_video"]["worker_configured"] is True
    assert payload["text_to_video"]["health"] == "healthy"
    assert "depends on the worker" in payload["text_to_video"]["note"]

def test_all_multimodal_capabilities_are_listed():
    payload = client.get("/capabilities").json()
    for modality in ("vision", "speech_to_text", "text_to_speech", "text_to_video", "image_to_video"):
        assert modality in payload
        assert payload[modality]["api"] == f"/v1/media/{modality}"

def test_media_task_requires_authentication():
    assert client.post("/v1/media/text_to_video", json={"prompt": "A cinematic mountain sunrise"}).status_code == 401

def test_media_task_fails_clearly_without_worker(monkeypatch):
    monkeypatch.delenv("RIKSDO_VIDEO_WORKER_URL", raising=False)
    response = client.post("/v1/media/text_to_video", headers=AUTH, json={"prompt": "A cinematic mountain sunrise"})
    assert response.status_code == 503
    assert "not connected" in response.json()["detail"].lower()

def test_media_task_rejects_unknown_modality():
    response = client.post("/v1/media/not_a_real_model", headers=AUTH, json={"prompt": "test"})
    assert response.status_code == 404

def test_chat_rejects_missing_bearer_token():
    response = client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "Hello"}]})
    assert response.status_code == 401

def test_chat_requires_server_key_configuration():
    unconfigured = TestClient(create_app(FakeEngine(), api_key=""))
    response = unconfigured.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "Hello"}]})
    assert response.status_code == 503

def test_capabilities_report_chat_disabled_without_service_key():
    unconfigured = TestClient(create_app(FakeEngine(), api_key=""))
    assert unconfigured.get("/capabilities").json()["chat"]["status"] == "disabled"

def test_chat_rejects_incorrect_bearer_token():
    response = client.post("/v1/chat/completions", headers={"Authorization": "Bearer definitely-wrong"}, json={"messages": [{"role": "user", "content": "Hello"}]})
    assert response.status_code == 401


def test_worker_timeouts_allow_long_video_generation(monkeypatch):
    from app.main import worker_timeout_seconds

    assert worker_timeout_seconds("text_to_video") == 900
    assert worker_timeout_seconds("image_to_video") == 900
    assert worker_timeout_seconds("text_to_speech") == 180
    assert worker_timeout_seconds("speech_to_text") == 300
    assert worker_timeout_seconds("vision") == 120


def test_worker_timeout_can_be_overridden_per_modality(monkeypatch):
    from app.main import worker_timeout_seconds

    monkeypatch.setenv("RIKSDO_TEXT_TO_VIDEO_WORKER_TIMEOUT_SECONDS", "1200")
    assert worker_timeout_seconds("text_to_video") == 1200
    monkeypatch.setenv("RIKSDO_TEXT_TO_VIDEO_WORKER_TIMEOUT_SECONDS", "0")
    assert worker_timeout_seconds("text_to_video") == 1



def test_media_task_uses_modality_specific_timeout(monkeypatch):
    observed = {}

    class WorkerResponse:
        def raise_for_status(self):
            return None
        def json(self):
            return {"job_id": "video_123", "status": "queued"}

    class FakeAsyncClient:
        def __init__(self, timeout):
            observed["timeout"] = timeout
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def post(self, *args, **kwargs):
            return WorkerResponse()

    monkeypatch.setenv("RIKSDO_VIDEO_WORKER_URL", "http://video-worker:8080")
    monkeypatch.setenv("RIKSDO_TEXT_TO_VIDEO_WORKER_TIMEOUT_SECONDS", "777")
    monkeypatch.setattr("app.main.httpx.AsyncClient", FakeAsyncClient)
    response = client.post(
        "/v1/media/text_to_video",
        headers=AUTH,
        json={"prompt": "A cinematic mountain sunrise"},
    )
    assert response.status_code == 200
    assert observed["timeout"] == 777


def test_media_job_status_forwards_to_worker(monkeypatch):
    class WorkerResponse:
        def raise_for_status(self):
            return None
        def json(self):
            return {"job_id": "job_123", "status": "processing", "progress": 42}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, url, **kwargs):
            assert url == "http://video-worker:8080/v1/jobs/job_123"
            assert kwargs["headers"]["Authorization"] == "Bearer worker-secret"
            return WorkerResponse()

    monkeypatch.setenv("RIKSDO_VIDEO_WORKER_URL", "http://video-worker:8080")
    monkeypatch.setenv("RIKSDO_VIDEO_WORKER_URL_TOKEN", "worker-secret")
    monkeypatch.setattr("app.main.httpx.AsyncClient", FakeAsyncClient)
    response = client.get("/v1/media/text_to_video/jobs/job_123", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["status"] == "processing"


def test_media_job_status_requires_authentication():
    assert client.get("/v1/media/text_to_video/jobs/job_123").status_code == 401


def test_media_job_status_rejects_invalid_job_id():
    response = client.get("/v1/media/text_to_video/jobs/bad.job", headers=AUTH)
    assert response.status_code == 400


def test_media_job_status_returns_404_for_unknown_worker_job(monkeypatch):
    import httpx

    class MissingResponse:
        def raise_for_status(self):
            request = httpx.Request("GET", "http://worker/v1/jobs/missing")
            response = httpx.Response(404, request=request)
            raise httpx.HTTPStatusError("missing", request=request, response=response)

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, *args, **kwargs):
            return MissingResponse()

    monkeypatch.setenv("RIKSDO_VIDEO_WORKER_URL", "http://video-worker:8080")
    monkeypatch.setattr("app.main.httpx.AsyncClient", FakeAsyncClient)
    response = client.get("/v1/media/text_to_video/jobs/missing", headers=AUTH)
    assert response.status_code == 404


def test_lightweight_gateway_disables_local_chat(monkeypatch):
    from app.main import create_app

    monkeypatch.setenv("RIKSDO_CHAT_ENABLED", "false")
    gateway = TestClient(create_app(FakeEngine(), api_key=API_KEY))
    assert gateway.get("/capabilities").json()["chat"]["status"] == "disabled"
    response = gateway.post(
        "/v1/chat/completions",
        headers=AUTH,
        json={"messages": [{"role": "user", "content": "hello"}]},
    )
    assert response.status_code == 503


def test_capability_probe_reports_gpu_worker_not_ready(monkeypatch):
    class NotReadyResponse:
        is_success = True
        def json(self):
            return {"status": "not_ready", "gpu": {"available": False}}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, *args, **kwargs):
            return NotReadyResponse()

    monkeypatch.setenv("RIKSDO_VIDEO_WORKER_URL", "http://video-worker:8080")
    monkeypatch.setattr("app.main.httpx.AsyncClient", FakeAsyncClient)
    payload = client.get("/capabilities").json()
    assert payload["text_to_video"]["health"] == "not_ready"



def test_cloud_gpu_video_requires_riksdo_authentication():
    assert client.get("/v1/gpu/video/provider-status").status_code == 401
    assert client.post("/v1/gpu/video/generate", json={"prompt": "A cinematic ocean sunrise", "cost_acknowledged": True}).status_code == 401


def test_paid_cloud_video_provider_is_disabled_by_zero_cost_policy(monkeypatch):
    monkeypatch.setenv("FAL_KEY", "must-not-be-used")
    response = client.get("/v1/gpu/video/provider-status", headers=AUTH)
    assert response.status_code == 200
    payload = response.json()
    assert payload["ready"] is False
    assert payload["generation_enabled"] is False
    assert payload["policy"] == "zero_cost_only"


def test_paid_cloud_video_generation_is_blocked_without_provider_call(monkeypatch):
    import httpx

    def forbidden_client(*args, **kwargs):
        raise AssertionError("Paid provider must never be contacted")

    monkeypatch.setenv("FAL_KEY", "must-not-be-used")
    monkeypatch.setattr(httpx, "AsyncClient", forbidden_client)
    response = client.post(
        "/v1/gpu/video/generate",
        headers=AUTH,
        json={"prompt": "A cinematic ocean sunrise", "cost_acknowledged": True},
    )
    assert response.status_code == 503
    assert "zero-cost policy" in response.json()["detail"]
    assert "No provider request was sent" in response.json()["detail"]


def test_paid_cloud_video_job_polling_is_disabled():
    response = client.get("/v1/gpu/video/jobs/old_job_123", headers=AUTH)
    assert response.status_code == 410


def test_chat_forwards_to_authenticated_qwen_worker(monkeypatch):
    observed = {}

    class WorkerResponse:
        def raise_for_status(self):
            return None
        def json(self):
            return {"object": "chat.completion", "choices": [{"message": {"content": "Qwen worker response"}}]}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def post(self, url, **kwargs):
            observed["url"] = url
            observed["headers"] = kwargs["headers"]
            observed["json"] = kwargs["json"]
            return WorkerResponse()

    monkeypatch.setenv("RIKSDO_CHAT_ENABLED", "false")
    monkeypatch.setenv("RIKSDO_CHAT_WORKER_URL", "https://qwen-worker.example")
    monkeypatch.setenv("RIKSDO_CHAT_WORKER_URL_TOKEN", "private-worker-token")
    monkeypatch.setattr("app.main.httpx.AsyncClient", FakeAsyncClient)
    gateway = TestClient(create_app(FakeEngine(), api_key=API_KEY))
    response = gateway.post(
        "/v1/chat/completions",
        headers=AUTH,
        json={"messages": [{"role": "user", "content": "hello"}], "max_tokens": 24},
    )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "Qwen worker response"
    assert observed["url"] == "https://qwen-worker.example/v1/chat/completions"
    assert observed["headers"]["Authorization"] == "Bearer private-worker-token"
    assert observed["json"]["max_tokens"] == 24


def test_chat_worker_health_is_reported(monkeypatch):
    class HealthyWorker:
        is_success = True
        def json(self):
            return {"status": "ok", "model_loaded": True}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def get(self, url, **kwargs):
            if url == "https://qwen-worker.example/health":
                return HealthyWorker()
            return HealthyWorker()

    monkeypatch.setenv("RIKSDO_CHAT_ENABLED", "false")
    monkeypatch.setenv("RIKSDO_CHAT_WORKER_URL", "https://qwen-worker.example")
    monkeypatch.setenv("RIKSDO_CHAT_WORKER_URL_TOKEN", "private-worker-token")
    monkeypatch.setattr("app.main.httpx.AsyncClient", FakeAsyncClient)
    gateway = TestClient(create_app(FakeEngine(), api_key=API_KEY))
    payload = gateway.get("/capabilities").json()
    assert payload["chat"]["status"] == "configured"
    assert payload["chat"]["health"] == "healthy"
