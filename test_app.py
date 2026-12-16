from __future__ import annotations

from types import SimpleNamespace
from typing import Iterator

import httpx
import pytest
from fastapi.testclient import TestClient

import app as app_module
from app import app, PAUSE_FILE


@pytest.fixture(autouse=True)
def _clean_pause_state() -> Iterator[None]:
    if PAUSE_FILE.exists():
        PAUSE_FILE.unlink()
    yield
    if PAUSE_FILE.exists():
        PAUSE_FILE.unlink()


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


def _ok_run(*args, **kwargs):  # noqa: ANN002, ANN003
    return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_health_endpoint(client: TestClient) -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["service"] == "arthur-mac-gui"
    assert "paused" in data
    assert "logical_screen" in data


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


def test_protected_apps_blocking(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "_frontmost_app", lambda: "Keychain Access")

    resp_click = client.post("/api/click", json={"x": 10, "y": 10, "force": False})
    assert resp_click.status_code == 403
    assert "Keychain Access" in resp_click.json()["detail"]

    monkeypatch.setattr(app_module.subprocess, "run", _ok_run)
    resp_force = client.post("/api/click", json={"x": 10, "y": 10, "force": True})
    assert resp_force.status_code == 200


def test_empty_frontmost_does_not_block(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # Lookup failure (empty frontmost) must not fail-closed the whole API.
    monkeypatch.setattr(app_module, "_frontmost_app", lambda: "")
    monkeypatch.setattr(app_module.subprocess, "run", _ok_run)

    resp = client.post("/api/click", json={"x": 10, "y": 10, "force": False})
    assert resp.status_code == 200


def test_negative_coordinates_rejected(client: TestClient) -> None:
    assert client.post("/api/click", json={"x": -1, "y": 10}).status_code == 422
    assert client.post("/api/click", json={"x": 10, "y": -5}).status_code == 422


def test_screenshot_param_validation(client: TestClient) -> None:
    assert client.get("/api/screenshot", params={"max_width": 0}).status_code == 422
    assert client.get("/api/screenshot", params={"display": 0}).status_code == 422
    assert client.get("/api/screenshot", params={"display": 99}).status_code == 422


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

    assert gated.post("/api/pause").status_code == 401
    assert gated.post("/api/pause", headers={"X-API-Key": "wrong"}).status_code == 401
    assert gated.get("/api/health").status_code == 200  # health always open
    assert gated.post("/api/pause", headers={"X-API-Key": "s3cret-token"}).status_code == 200
