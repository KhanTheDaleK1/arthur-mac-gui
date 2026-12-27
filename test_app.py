from __future__ import annotations

import importlib
import json
import logging
import time
from types import SimpleNamespace
from typing import Callable, Iterator, List

import httpx
import pytest
from fastapi.testclient import TestClient

import app as app_module
from app import app, PAUSE_FILE


@pytest.fixture(autouse=True)
def _clean_state() -> Iterator[None]:
    # Clean up pause file
    if PAUSE_FILE.exists():
        PAUSE_FILE.unlink()
    
    # Clean up rate limit store
    app_module._rate_limit_store.clear()
    
    yield
    
    # Clean up pause file
    if PAUSE_FILE.exists():
        PAUSE_FILE.unlink()
        
    # Clean up rate limit store
    app_module._rate_limit_store.clear()


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture()
def install_cliclick_ok(monkeypatch: pytest.MonkeyPatch) -> Callable[[], List[List[str]]]:
    """Scope cliclick success-stubbing to the requesting test only.

    Patches ``app_module._run_cliclick`` (the single funnel for all input
    endpoints) instead of the global ``subprocess.run``. Returns a factory
    that installs the stub and yields the recorded command list, so tests
    can assert the exact cliclick argv when needed. ``monkeypatch`` undoes
    the patch automatically at teardown — nothing leaks across tests.
    """

    def _install() -> List[List[str]]:
        recorded: List[List[str]] = []

        def _fake_run_cliclick(cmd, timeout, fail_detail):  # noqa: ANN001, ANN202
            recorded.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(app_module, "_run_cliclick", _fake_run_cliclick)
        return recorded

    return _install


@pytest.fixture()
def frontmost_app(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Factory to stub the frontmost-app lookup for a single test."""

    def _set(name: str) -> None:
        monkeypatch.setattr(app_module, "_frontmost_app", lambda: name)

    return _set


def test_input_click_endpoint(client: TestClient, install_cliclick_ok) -> None:
    recorded = install_cliclick_ok()
    resp = client.post("/api/click", json={"x": 50, "y": 50, "button": "left"})
    assert resp.status_code == 200
    assert len(recorded) == 1
    assert recorded[0][-1] == "c:50,50"

    # Test validation
    assert client.post("/api/click", json={"x": -1, "y": 50}).status_code == 422


def test_status_endpoint(client: TestClient) -> None:
    # Reset state
    app_module._total_requests.value = 5
    app_module._rate_limit_rejections.value = 1
    app_module._rate_limit_store.clear()
    app_module._rate_limit_store["127.0.0.1"] = {"tokens": 15.0, "last_update": time.time()}

    resp = client.get("/api/status", headers={"X-API-TOKEN": "test"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["service"] == "arthur-mac-gui"
    assert "uptime_seconds" in data
    assert data["rate_limit_rejections"] == 1
    assert "127.0.0.1" in data["active_buckets"]
    assert "load_average" in data
    assert "paused" in data


def test_health_endpoint(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # Force dependencies to exist/be accessible for deterministic basic health test
    monkeypatch.setattr(app_module.os.path, "exists", lambda p: True)
    monkeypatch.setattr(app_module.os, "access", lambda p, mode: True)

    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["service"] == "arthur-mac-gui"
    assert data["cliclick_installed"] is True
    assert data["screencapture_installed"] is True
    assert "paused" in data
    assert "logical_screen" in data


def test_health_endpoint_dependency_failures(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # Test missing cliclick
    def fake_exists(path: str) -> bool:
        if path == app_module.CLICLICK:
            return False
        return True

    monkeypatch.setattr(app_module.os.path, "exists", fake_exists)
    monkeypatch.setattr(app_module.os, "access", lambda p, mode: True)

    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is False
    assert data["cliclick_installed"] is False
    assert data["screencapture_installed"] is True

    # Test missing screencapture
    def fake_exists_sc(path: str) -> bool:
        if path == "/usr/sbin/screencapture":
            return False
        return True

    monkeypatch.setattr(app_module.os.path, "exists", fake_exists_sc)
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is False
    assert data["screencapture_installed"] is False


def test_root_endpoint(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert response.json()["service"] == "arthur-mac-gui"


def test_pause_resume_state(client: TestClient) -> None:
    resp_pause = client.post("/api/pause")
    assert resp_pause.status_code == 200
    assert resp_pause.json()["paused"] is True
    assert PAUSE_FILE.exists()

    assert client.post("/api/click", json={"x": 100, "y": 100}).status_code == 423
    assert client.post("/api/type", json={"text": "hello"}).status_code == 423

    resp_resume = client.post("/api/resume")
    assert resp_resume.status_code == 200
    assert resp_resume.json()["paused"] is False
    assert not PAUSE_FILE.exists()


def test_protected_apps_blocking(client: TestClient, frontmost_app, install_cliclick_ok) -> None:  # noqa: ANN001
    frontmost_app("Keychain Access")

    resp_click = client.post("/api/click", json={"x": 10, "y": 10, "force": False})
    assert resp_click.status_code == 403
    assert "Keychain Access" in resp_click.json()["detail"]

    recorded = install_cliclick_ok()
    resp_force = client.post("/api/click", json={"x": 10, "y": 10, "force": True})
    assert resp_force.status_code == 200
    assert len(recorded) == 1 and recorded[0][-1].endswith(":10,10")


def test_empty_frontmost_does_not_block(client: TestClient, frontmost_app, install_cliclick_ok) -> None:  # noqa: ANN001
    # Lookup failure (empty frontmost) must not fail-closed the whole API.
    frontmost_app("")
    recorded = install_cliclick_ok()

    resp = client.post("/api/click", json={"x": 10, "y": 10, "force": False})
    assert resp.status_code == 200
    assert len(recorded) == 1


def test_negative_coordinates_rejected(client: TestClient) -> None:
    assert client.post("/api/click", json={"x": -1, "y": 10}).status_code == 422
    assert client.post("/api/click", json={"x": 10, "y": -5}).status_code == 422
    assert client.post("/api/click", json={"x": 100001, "y": 10}).status_code == 422
    assert client.post("/api/click", json={"x": 10, "y": 100001}).status_code == 422
    assert client.post("/api/click", json={"x": 10, "y": 10, "button": "invalid"}).status_code == 422


def test_screenshot_param_validation(client: TestClient) -> None:
    assert client.get("/api/screenshot", params={"max_width": 0}).status_code == 422
    assert client.get("/api/screenshot", params={"quality": 5}).status_code == 422
    assert client.get("/api/screenshot", params={"quality": 101}).status_code == 422
    assert client.get("/api/screenshot", params={"display": 0}).status_code == 422
    assert client.get("/api/screenshot", params={"display": 99}).status_code == 422


def test_screenshot_quality_parameter(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image as _Image

    fake_img = _Image.new("RGB", (100, 100), (255, 255, 255))
    monkeypatch.setattr(app_module, "_capture_screen_pil", lambda **kw: (fake_img, 1920, 1080))

    resp_low = client.get("/api/screenshot", params={"quality": 20})
    resp_high = client.get("/api/screenshot", params={"quality": 95})

    assert resp_low.status_code == 200
    assert resp_high.status_code == 200
    # Lower quality JPEG should generally produce smaller payload size
    assert len(resp_low.content) < len(resp_high.content)


def test_vision_upstream_down_returns_503(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # Screenshot must succeed for the vision path to reach the upstream call;
    # stub it so the test is independent of Screen Recording permission.
    from PIL import Image as _Image

    fake_img = _Image.new("RGB", (64, 32), (10, 20, 30))
    monkeypatch.setattr(app_module, "_capture_screen_pil", lambda **kw: (fake_img, 1920, 1080))

    class _BoomClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, *args, **kwargs):  # noqa: ANN002, ANN003
            raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(app_module.httpx, "Client", lambda **kw: _BoomClient())

    resp = client.post("/api/vision", json={"question": "hi"})
    assert resp.status_code == 503
    assert "upstream" in resp.json()["detail"]


def test_vision_success_path(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    import io as _io

    from PIL import Image as _Image

    img = _Image.new("RGB", (64, 32), (10, 20, 30))
    monkeypatch.setattr(app_module, "_capture_screen_pil", lambda **kw: (img, 1920, 1080))

    captured: dict = {}

    class _FakeResp:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return {"choices": [{"message": {"content": "  A desktop with a window.  "}}]}

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, headers=None, json=None):  # noqa: A002
            captured["url"] = url
            captured["headers"] = headers or {}
            captured["model"] = (json or {}).get("model")
            return _FakeResp()

    monkeypatch.setattr(app_module.httpx, "Client", lambda **kw: _FakeClient())
    monkeypatch.setattr(app_module, "OMNIROUTE_KEY", "test-key-123")

    resp = client.post("/api/vision", json={"question": "what is open?"})
    assert resp.status_code == 200
    assert resp.json()["analysis"] == "A desktop with a window."
    assert captured["model"] == "free-homelab"
    assert captured["headers"].get("Authorization") == "Bearer test-key-123"
    _ = _io  # silence unused import lint in minimal environments


def test_api_token_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "API_TOKEN", "s3cret-token")
    gated = TestClient(app)

    assert gated.post("/api/pause").status_code == 403
    assert gated.post("/api/pause", headers={"X-API-TOKEN": "wrong"}).status_code == 403
    assert gated.get("/api/health").status_code == 200  # health always open
    assert gated.post("/api/pause", headers={"X-API-TOKEN": "s3cret-token"}).status_code == 200


def test_unset_api_token_emits_startup_warning(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    # Reloading the module with ARTHUR_API_TOKEN unset must warn (opt-in
    # default stays unauthenticated, but never silently). The warning is
    # emitted at import time, so drive caplog during the reload.
    monkeypatch.delenv("ARTHUR_API_TOKEN", raising=False)
    with caplog.at_level(logging.WARNING, logger="arthur-mac-gui"):
        importlib.reload(app_module)
        messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("ARTHUR_API_TOKEN is unset" in m for m in messages)
    # Reloading must not break the app: health still answers.
    assert TestClient(app_module.app).get("/api/health").status_code == 200


def test_screen_logical_size_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    # system_profiler is slow; after the first probe the size must be cached
    # so repeat lookups for the same display make no new subprocess call.
    calls: List[int] = []
    payload = {"SPDisplaysDataType": [{"spdisplays_ndrvs": [{"_spdisplays_resolution": "1512 x 982"}]}]}

    def _fake_run(cmd, **kwargs):  # noqa: ANN001, ANN202
        calls.append(1)
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(app_module, "_screen_size_cache", {})
    monkeypatch.setattr(app_module.subprocess, "run", _fake_run)

    assert app_module._screen_logical_size(1) == (1512, 982)
    assert app_module._screen_logical_size(1) == (1512, 982)
    assert app_module._screen_logical_size(1) == (1512, 982)
    assert len(calls) == 1

    # The (1920, 1080) fallback must NOT be cached: a failed probe leaves the
    # cache untouched so a later call can recover the real size.
    monkeypatch.setattr(app_module, "_screen_size_cache", {})

    def _failing_run(cmd, **kwargs):  # noqa: ANN001, ANN202
        return SimpleNamespace(returncode=1, stdout="", stderr="boom")

    monkeypatch.setattr(app_module.subprocess, "run", _failing_run)
    assert app_module._screen_logical_size(2) == (1920, 1080)
    assert app_module._screen_size_cache == {}


def test_metrics_endpoint(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # Reset counters and rate limit store
    app_module._total_requests.value = 0
    app_module._rate_limit_rejections.value = 0
    app_module._rate_limit_store.clear()

    # Make some requests
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/health").status_code == 200

    # Trigger rate limit rejection
    monkeypatch.setattr(app_module, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(app_module, "RATE_LIMIT_BURST", 1)
    monkeypatch.setattr(app_module, "RATE_LIMIT_REFILL_RATE", 0.0)

    # First request consumes token
    assert client.get("/api/health").status_code == 200
    # Second request hits 429
    assert client.get("/api/health").status_code == 429

    # Check /api/metrics
    resp = client.get("/api/metrics")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["total_requests"] >= 4
    assert data["rate_limit_rejections"] >= 1
    assert "rate_limit_buckets" not in data
    assert data["status"] == "degraded"  # rejections occurred during this test

    # Test include_buckets=True
    resp_with_buckets = client.get("/api/metrics", params={"include_buckets": True})
    assert resp_with_buckets.status_code == 200
    assert "rate_limit_buckets" in resp_with_buckets.json()

    # Test default include_buckets=False
    resp_default = client.get("/api/metrics")
    assert resp_default.status_code == 200
    assert "rate_limit_buckets" not in resp_default.json()

    # Test include_buckets=False explicitly
    resp_no_buckets = client.get("/api/metrics", params={"include_buckets": False})
    assert resp_no_buckets.status_code == 200
    data_no_buckets = resp_no_buckets.json()
    assert "rate_limit_buckets" not in data_no_buckets

    # Test reset=True
    resp_reset = client.get("/api/metrics", params={"reset": True})
    assert resp_reset.status_code == 200
    data_reset = resp_reset.json()
    assert data_reset["total_requests"] == 0
    assert data_reset["rate_limit_rejections"] == 0
    assert data_reset["status"] == "healthy"

    # Test include_buckets=False
    resp_no_buckets = client.get("/api/metrics", params={"include_buckets": False})
    assert resp_no_buckets.status_code == 200
    data_no_buckets = resp_no_buckets.json()
    assert "rate_limit_buckets" not in data_no_buckets

    # Test reset=True
    resp_reset = client.get("/api/metrics", params={"reset": True})
    assert resp_reset.status_code == 200
    data_reset = resp_reset.json()
    assert data_reset["total_requests"] == 0
    assert data_reset["rate_limit_rejections"] == 0
    assert data_reset["status"] == "healthy"


def test_rate_limiting(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # Temporarily set a very tight rate limit for testing
    monkeypatch.setattr(app_module, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(app_module, "RATE_LIMIT_BURST", 2)
    monkeypatch.setattr(app_module, "RATE_LIMIT_REFILL_RATE", 0.0)
    
    # Clear rate limit store
    app_module._rate_limit_store.clear()

    # First two requests to /api/health should succeed
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/health").status_code == 200

    # Third request should be rate limited with 429 Too Many Requests
    resp = client.get("/api/health")
    assert resp.status_code == 429
    assert "Too many requests" in resp.json()["detail"]



def test_screenshot_crop_endpoint_and_params(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image as _Image

    fake_img = _Image.new("RGB", (200, 200), (100, 100, 100))
    monkeypatch.setattr(app_module, "_capture_screen_pil", lambda **kw: (fake_img, 100, 100))

    # Test /api/screenshot with crop params (x, y, w, h) in logical coordinates
    resp = client.get("/api/screenshot", params={"x": 10, "y": 10, "w": 50, "h": 50})
    assert resp.status_code == 200

    # The dedicated /api/screenshot/crop route must no longer exist.
    assert client.get("/api/screenshot/crop", params={"x": 0, "y": 0, "w": 40, "h": 40}).status_code == 404

    # Test validation
    assert client.get("/api/screenshot", params={"x": -1, "y": 0, "w": 10, "h": 10}).status_code == 422
    assert client.get("/api/screenshot", params={"x": 0, "y": 0, "w": 0, "h": 10}).status_code == 422
    assert client.get("/api/screenshot", params={"x": 101, "y": 0}).status_code == 422
    assert client.get("/api/screenshot", params={"x": 0, "y": 101}).status_code == 422



def test_screenshot_crop_scales_logical_coordinates(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image as _Image

    # Captured image is 200x200 px while logical screen is 100x100 points,
    # so logical coords are scaled by 2: logical box (10, 10, 30, 30)
    # must map to pixel box (20, 20, 60, 60).
    fake_img = _Image.new("RGB", (200, 200), (0, 0, 0))
    monkeypatch.setattr(app_module, "_capture_screen_pil", lambda **kw: (fake_img, 100, 100))

    resp = client.get("/api/screenshot", params={"x": 10, "y": 10, "w": 20, "h": 20})
    assert resp.status_code == 200

    from io import BytesIO
    from PIL import Image

    cropped = Image.open(BytesIO(resp.content))
    assert cropped.size == (40, 40)


def test_health_with_screen_check(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # Stub screen capture to avoid actual OS calls
    from PIL import Image as _Image
    fake_img = _Image.new("RGB", (100, 100), (0, 0, 0))
    monkeypatch.setattr(app_module, "_capture_screen_pil", lambda **kw: (fake_img, 100, 100))

    response = client.get("/api/health", params={"check_screen": True})
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["screen_recording_ok"] is True
    assert data["screen_error"] == ""


def test_rate_limit_ttl_cleanup(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(app_module, "RATE_LIMIT_TTL", 0.1)  # 0.1 second TTL

    app_module._rate_limit_store.clear()
    
    # Insert an expired entry
    old_time = time.time() - 5.0
    app_module._rate_limit_store["192.168.1.50"] = {"tokens": 30.0, "last_update": old_time}
    assert "192.168.1.50" in app_module._rate_limit_store

    # Wait to ensure time has passed beyond TTL
    time.sleep(0.2)

    # Make a request to trigger middleware cleanup
    resp = client.get("/api/health")
    assert resp.status_code == 200

    # The expired entry should be cleaned up
    assert "192.168.1.50" not in app_module._rate_limit_store


def test_request_tracing_middleware(client: TestClient) -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    assert "X-Request-ID" in resp.headers
    request_id = resp.headers["X-Request-ID"]
    # Verify it is a valid UUID format
    import uuid
    parsed_uuid = uuid.UUID(request_id)
    assert str(parsed_uuid) == request_id






