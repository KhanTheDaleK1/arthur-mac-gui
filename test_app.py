from __future__ import annotations

import os
from fastapi.testclient import TestClient
import pytest

from app import app, PAUSE_FILE, PROTECTED_APPS

client = TestClient(app)


def test_health_endpoint() -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["service"] == "arthur-mac-gui"
    assert "paused" in data
    assert "logical_screen" in data


def test_pause_resume_state() -> None:
    # Ensure clean start
    if PAUSE_FILE.exists():
        PAUSE_FILE.unlink()

    # Pause
    resp_pause = client.post("/api/pause")
    assert resp_pause.status_code == 200
    assert resp_pause.json()["paused"] is True
    assert PAUSE_FILE.exists()

    # Check that input endpoints block when paused
    resp_click = client.post("/api/click", json={"x": 100, "y": 100})
    assert resp_click.status_code == 423

    resp_type = client.post("/api/type", json={"text": "hello"})
    assert resp_type.status_code == 423

    # Resume
    resp_resume = client.post("/api/resume")
    assert resp_resume.status_code == 200
    assert resp_resume.json()["paused"] is False
    assert not PAUSE_FILE.exists()


def test_protected_apps_blocking(monkeypatch: pytest.MonkeyPatch) -> None:
    if PAUSE_FILE.exists():
        PAUSE_FILE.unlink()

    # Mock _frontmost_app to return a protected app name
    import app as app_module
    monkeypatch.setattr(app_module, "_frontmost_app", lambda: "Keychain Access")

    resp_click = client.post("/api/click", json={"x": 10, "y": 10, "force": False})
    assert resp_click.status_code == 403
    assert "Keychain Access" in resp_click.json()["detail"]

    # Force should bypass protection
    # We mock cliclick execution to prevent actual shell call if cliclick is missing in test env
    monkeypatch.setattr(subprocess_run := app_module.subprocess, "run", lambda *args, **kwargs: type("Obj", (object,), {"returncode": 0, "stdout": "", "stderr": ""}))
    
    # Wait, let's also test force=True
    resp_force = client.post("/api/click", json={"x": 10, "y": 10, "force": True})
    assert resp_force.status_code == 200
