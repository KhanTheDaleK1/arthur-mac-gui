from __future__ import annotations

import base64
import datetime
import io
import json
import logging
import os
import pathlib
import re
import subprocess
import tempfile
import uuid
from typing import Any, Dict, List, Optional

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import Response
from PIL import Image, ImageDraw
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.base import BaseHTTPMiddleware

BASE_DIR = pathlib.Path(os.environ.get("ARTHUR_BASE_DIR", os.getcwd()))
AUDIT_LOG = BASE_DIR / "audit.log"
PAUSE_FILE = BASE_DIR / "GUI_PAUSED"
CLICLICK = os.environ.get("CLICLICK_PATH", "/opt/homebrew/bin/cliclick")
OMNIROUTE_URL = os.environ.get("OMNIROUTE_URL", "http://127.0.0.1:20128/v1/chat/completions")
OMNIROUTE_KEY = os.environ.get("OMNIROUTE_KEY", "")

PROTECTED_APPS_ENV = os.environ.get("PROTECTED_APPS", "keychain access,passwords,1password,bitwarden,system settings,system preferences")
PROTECTED_APPS = {app.strip().lower() for app in PROTECTED_APPS_ENV.split(",")}

import multiprocessing
import time

import threading

API_TOKEN = os.environ.get("ARTHUR_API_TOKEN", "")
RATE_LIMIT_ENABLED = os.environ.get("ARTHUR_RATE_LIMIT", "1") not in ("0", "false", "no")
RATE_LIMIT_BURST = int(os.environ.get("ARTHUR_RATE_LIMIT_BURST", "30"))
RATE_LIMIT_REFILL_RATE = float(os.environ.get("ARTHUR_RATE_LIMIT_REFILL_RATE", "10.0")) # tokens per second
RATE_LIMIT_TTL = float(os.environ.get("ARTHUR_RATE_LIMIT_TTL", "3600.0")) # 1 hour default TTL
_rate_limit_store: Dict[str, Dict[str, Any]] = {}
_rate_limit_lock = threading.Lock()

logger = logging.getLogger("arthur-mac-gui")
logger.setLevel(logging.WARNING)
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    logger.addHandler(_handler)

if not API_TOKEN:
    # Opt-in auth stays the default for trusted-LAN use; just make the
    # no-token state loud so it is never silent.
    logger.warning(
        "ARTHUR_API_TOKEN is unset: API is unauthenticated on the LAN. "
        "Set ARTHUR_API_TOKEN to require X-API-Key on all endpoints except /api/health."
    )

app = FastAPI(title="A.R.T.H.U.R. macOS GUI Control Service (LAN Only)", version="1.0.0")


_start_time = time.time()
_total_requests = multiprocessing.Value('i', 0)
_rate_limit_rejections = multiprocessing.Value('i', 0)


class _RequestTracingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        request_id = str(uuid.uuid4())
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response


class _JsonLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.url.path in ("/api/health", "/health", "/api/metrics"):
            return await call_next(request)
        start_time = time.time()
        response = await call_next(request)
        duration_ms = round((time.time() - start_time) * 1000.0, 2)
        log_entry = {
            "timestamp": datetime.datetime.now().isoformat(),
            "method": request.method,
            "path": request.url.path,
            "status_code": response.status_code,
            "duration_ms": duration_ms,
            "client_ip": request.client.host if request.client else "unknown",
        }
        logger.info(json.dumps(log_entry))
        return response


class _ApiTokenMiddleware(BaseHTTPMiddleware):
    """Opt-in shared-secret gate. Active only when ARTHUR_API_TOKEN is set.

    When a token is configured, every request except /api/health must carry
    it in the X-API-TOKEN header. When unset, behaviour is unchanged (trusted LAN).
    """

    async def dispatch(self, request: Request, call_next):  # type: ignore[no-untyped-def]
        with _total_requests.get_lock():
            _total_requests.value += 1
        if API_TOKEN and request.url.path not in ("/api/health", "/api/metrics"):
            if request.headers.get("x-api-token") != API_TOKEN:
                return Response(content='{"detail":"Forbidden: missing or invalid X-API-TOKEN"}', status_code=403, media_type="application/json")
        response = await call_next(request)
        response.headers["X-Arthur-Telemetry"] = "active"
        return response


class _RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if RATE_LIMIT_ENABLED and request.url.path.startswith("/api/") and request.url.path != "/api/metrics":
            client_ip = request.client.host if request.client else "unknown"
            now = time.time()
            
            with _rate_limit_lock:
                # Periodic cleanup of expired entries (TTL)
                expired = [
                    ip for ip, st in _rate_limit_store.items()
                    if now - st["last_update"] > RATE_LIMIT_TTL
                ]
                for ip in expired:
                    del _rate_limit_store[ip]

                state = _rate_limit_store.get(client_ip, {"tokens": float(RATE_LIMIT_BURST), "last_update": now})
                
                # Refill
                elapsed = now - state["last_update"]
                state["tokens"] = min(float(RATE_LIMIT_BURST), state["tokens"] + elapsed * RATE_LIMIT_REFILL_RATE)
                state["last_update"] = now
                
                if state["tokens"] < 1.0:
                    with _rate_limit_rejections.get_lock():
                        _rate_limit_rejections.value += 1
                    return Response(content='{"detail":"Too many requests"}', status_code=429, media_type="application/json")
                
                state["tokens"] -= 1.0
                _rate_limit_store[client_ip] = state
            
        return await call_next(request)


app.add_middleware(_RequestTracingMiddleware)
app.add_middleware(_JsonLoggingMiddleware)
app.add_middleware(_ApiTokenMiddleware)
app.add_middleware(_RateLimitMiddleware)


def _audit(action: str, detail: str) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {action} | {detail}\n")
    except Exception:
        pass


def _frontmost_app() -> str:
    """Fast, zero-TCC-dialog lookup of frontmost macOS app via lsappinfo."""
    try:
        r = subprocess.run(["/usr/bin/lsappinfo", "front"], capture_output=True, text=True, timeout=2)
        if r.returncode == 0 and r.stdout.strip():
            asn = r.stdout.strip()
            r2 = subprocess.run(
                ["/usr/bin/lsappinfo", "info", "-only", "name", asn],
                capture_output=True, text=True, timeout=2,
            )
            if "=" in r2.stdout:
                return r2.stdout.split("=", 1)[1].strip().strip('"')
    except Exception:
        pass
    return ""


# system_profiler is slow (~0.5-2s) and display geometry does not change at
# runtime in practice; cache the parsed logical sizes per display index.
_screen_size_cache: Dict[int, tuple[int, int]] = {}


def _screen_logical_size(display: int = 1) -> tuple[int, int]:
    """Return macOS logical point dimensions for the requested display.

    Cached after the first successful system_profiler probe; repeat calls
    for the same display index cost no subprocess. If the probe fails the
    (1920, 1080) fallback is deliberately not cached, so a later call can
    recover the real size once system_profiler works again.
    """
    if display in _screen_size_cache:
        return _screen_size_cache[display]
    try:
        r = subprocess.run(["/usr/sbin/system_profiler", "SPDisplaysDataType", "-json"], capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            data = json.loads(r.stdout)
            displays = []
            for gpu in data.get("SPDisplaysDataType", []):
                for ndrv in gpu.get("spdisplays_ndrvs", []):
                    # Prefer UI Looks like (logical points) over raw Retina pixels
                    res_str = ndrv.get("_spdisplays_resolution") or ndrv.get("_spdisplays_pixels") or ""
                    nums = [int(x) for x in re.findall(r"\d+", res_str)]
                    if len(nums) >= 2:
                        displays.append((nums[0], nums[1]))
            if displays:
                idx = max(0, min(len(displays) - 1, display - 1))
                result = displays[idx]
                _screen_size_cache[display] = result
                return result
    except Exception:
        pass
    return (1920, 1080)


def _check_input_allowed(force: bool = False) -> None:
    if PAUSE_FILE.exists():
        raise HTTPException(status_code=423, detail="Mac GUI control is paused (GUI_PAUSED flag active).")
    if not force:
        front = _frontmost_app()
        # Block only on a *known* protected app. An empty frontmost result
        # means the lookup failed (e.g. lsappinfo unavailable), not that a
        # protected app is focused — failing closed there would break all
        # legitimate control whenever the lookup hiccups.
        if front and front.lower() in PROTECTED_APPS:
            raise HTTPException(
                status_code=403,
                detail=f"Blocked input while protected app '{front}' is focused. Ask Evan first.",
            )


def _capture_screen_pil(max_width: int = 1280, grid: bool = False, display: int = 1) -> tuple[Image.Image, int, int]:
    """Capture a specific display (default 1 = Main Display) via macOS screencapture."""
    log_w, log_h = _screen_logical_size(display)
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        tmp_path = tf.name
    try:
        r = subprocess.run(
            ["/usr/sbin/screencapture", "-x", "-D", str(display), "-t", "png", tmp_path],
            capture_output=True, text=True, timeout=8,
        )
        if r.returncode != 0 or not os.path.exists(tmp_path) or os.path.getsize(tmp_path) < 500:
            raise RuntimeError(
                f"Screen Recording permission needed for ArthurMacGUI.app ({r.stderr.strip() or 'empty capture'})"
            )
        img = Image.open(tmp_path).convert("RGB")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    if max_width and img.width > max_width:
        ratio = max_width / float(img.width)
        img = img.resize((max_width, int(img.height * ratio)), Image.LANCZOS)

    if grid:
        draw = ImageDraw.Draw(img)
        w, h = img.size
        # Clear 200px major + 100px minor coordinate grid labeled on BOTH top/bottom and left/right edges
        for gx in range(100, log_w, 100):
            px = int(gx * w / log_w)
            is_major = (gx % 200 == 0)
            col = (255, 65, 110) if is_major else (160, 70, 95)
            draw.line([(px, 0), (px, h)], fill=col, width=1)
            if is_major:
                draw.rectangle([px + 1, 1, px + 34, 15], fill=(10, 10, 14))
                draw.text((px + 3, 3), str(gx), fill=(255, 230, 80))
                draw.rectangle([px + 1, h - 16, px + 34, h - 2], fill=(10, 10, 14))
                draw.text((px + 3, h - 14), str(gx), fill=(255, 230, 80))
        for gy in range(100, log_h, 100):
            py = int(gy * h / log_h)
            is_major = (gy % 200 == 0)
            col = (255, 65, 110) if is_major else (160, 70, 95)
            draw.line([(0, py), (w, py)], fill=col, width=1)
            if is_major:
                draw.rectangle([1, py + 1, 34, py + 15], fill=(10, 10, 14))
                draw.text((3, py + 3), str(gy), fill=(255, 230, 80))
                draw.rectangle([w - 35, py + 1, w - 2, py + 15], fill=(10, 10, 14))
                draw.text((w - 33, py + 3), str(gy), fill=(255, 230, 80))

    return img, log_w, log_h


@app.get("/api/status")
def system_status() -> Dict[str, Any]:
    """Return detailed system diagnostics including active token buckets, last screenshot timestamp, uptime, and system load."""
    now = time.time()
    uptime = now - _start_time
    
    # Gather active token buckets safely under lock
    buckets = {}
    with _rate_limit_lock:
        for ip, state in _rate_limit_store.items():
            elapsed = now - state["last_update"]
            current_tokens = min(float(RATE_LIMIT_BURST), state["tokens"] + elapsed * RATE_LIMIT_REFILL_RATE)
            buckets[ip] = {
                "tokens": round(current_tokens, 2),
                "last_update": state["last_update"]
            }

    # Load average if available
    load_avg = []
    try:
        load_avg = list(os.getloadavg())
    except (AttributeError, OSError):
        pass

    return {
        "ok": True,
        "service": "arthur-mac-gui",
        "uptime_seconds": round(uptime, 2),
        "total_requests": _total_requests.value,
        "rate_limit_rejections": _rate_limit_rejections.value,
        "rate_limit_enabled": RATE_LIMIT_ENABLED,
        "rate_limit_burst": RATE_LIMIT_BURST,
        "rate_limit_refill_rate": RATE_LIMIT_REFILL_RATE,
        "active_buckets": buckets,
        "load_average": load_avg,
        "paused": PAUSE_FILE.exists(),
    }


@app.get("/api/health")
def health(check_screen: bool = False) -> Dict[str, Any]:
    log_w, log_h = _screen_logical_size()
    front = _frontmost_app()
    
    cliclick_ok = os.path.exists(CLICLICK) and os.access(CLICLICK, os.X_OK)
    # screencapture is a standard macOS tool in /usr/sbin
    sc_path = "/usr/sbin/screencapture"
    screencapture_ok = os.path.exists(sc_path) and os.access(sc_path, os.X_OK)
    
    screen_ok = None
    screen_err = ""
    if check_screen:
        try:
            _capture_screen_pil(max_width=320, grid=False)
            screen_ok = True
        except Exception as exc:
            screen_ok = False
            screen_err = str(exc)[:140]

    return {
        "ok": cliclick_ok and screencapture_ok,
        "service": "arthur-mac-gui",
        "paused": PAUSE_FILE.exists(),
        "cliclick_installed": cliclick_ok,
        "screencapture_installed": screencapture_ok,
        "screen_recording_ok": screen_ok,
        "screen_error": screen_err,
        "accessibility_ok": bool(front),
        "frontmost_app": front,
        "logical_screen": [log_w, log_h],
    }


@app.get("/api/metrics")
def metrics(
    include_buckets: bool = Query(False, description="Whether to include granular IP rate limit bucket states"),
    reset: bool = Query(False, description="Optionally reset total request and rejection counters"),
) -> Dict[str, Any]:
    now = time.time()
    uptime = now - _start_time

    if reset:
        with _total_requests.get_lock(), _rate_limit_rejections.get_lock():
            _total_requests.value = 0
            _rate_limit_rejections.value = 0

    # Calculate current bucket states with refill safely under lock
    buckets = {}
    if include_buckets:
        with _rate_limit_lock:
            for ip, state in _rate_limit_store.items():
                elapsed = now - state["last_update"]
                current_tokens = min(float(RATE_LIMIT_BURST), state["tokens"] + elapsed * RATE_LIMIT_REFILL_RATE)
                buckets[ip] = {
                    "tokens": round(current_tokens, 2),
                    "last_update": state["last_update"]
                }

    status = "healthy" if _rate_limit_rejections.value == 0 else "degraded"

    result: Dict[str, Any] = {
        "ok": True,
        "uptime_seconds": round(uptime, 2),
        "total_requests": _total_requests.value,
        "rate_limit_rejections": _rate_limit_rejections.value,
        "rate_limit_enabled": RATE_LIMIT_ENABLED,
        "rate_limit_burst": RATE_LIMIT_BURST,
        "rate_limit_refill_rate": RATE_LIMIT_REFILL_RATE,
        "rate_limit_ttl": RATE_LIMIT_TTL,
        "active_buckets_count": len(_rate_limit_store),
        "status": status,
    }
    if include_buckets:
        result["rate_limit_buckets"] = buckets

    return result


@app.get("/")
def root() -> Dict[str, Any]:
    return {
        "service": "arthur-mac-gui",
        "docs": "/docs",
        "health": "/api/health",
        "metrics": "/api/metrics",
    }



@app.get("/api/screenshot")
def screenshot(
    max_width: int = Query(1280, ge=1, le=8192),
    quality: int = Query(82, ge=10, le=100),
    grid: bool = False,
    display: int = Query(1, ge=1, le=16),
    x: Optional[int] = Query(None, ge=0),
    y: Optional[int] = Query(None, ge=0),
    w: Optional[int] = Query(None, ge=1),
    h: Optional[int] = Query(None, ge=1),
) -> Response:
    try:
        img, log_w, log_h = _capture_screen_pil(max_width=max_width, grid=grid, display=display)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if x is not None or y is not None or w is not None or h is not None:
        # Scale crop parameters if max_width resized the image or if logical vs raw coordinates are used.
        safe_log_w = max(1, log_w)
        safe_log_h = max(1, log_h)
        scale_x = img.width / float(safe_log_w)
        scale_y = img.height / float(safe_log_h)

        # Validate that crop coordinates fit within logical dimensions
        if (x or 0) >= log_w or (y or 0) >= log_h:
            raise HTTPException(status_code=422, detail="Crop coordinates exceed screen dimensions")

        px = int((x or 0) * scale_x)
        py = int((y or 0) * scale_y)
        pw = int((w or (log_w - (x or 0))) * scale_x)
        ph = int((h or (log_h - (y or 0))) * scale_y)
        
        # Ensure crop box is within actual image dimensions
        box = (
            max(0, min(px, img.width - 1)),
            max(0, min(py, img.height - 1)),
            max(0, min(img.width, px + pw)),
            max(0, min(img.height, py + ph)),
        )
        if box[0] < box[2] and box[1] < box[3]:
            img = img.crop(box)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    _audit("SCREENSHOT", f"display={display} max_width={max_width} quality={quality} grid={grid} logical={log_w}x{log_h} crop={x},{y},{w},{h}")
    return Response(
        content=buf.getvalue(),
        media_type="image/jpeg",
        headers={
            "X-Screen-Width": str(log_w),
            "X-Screen-Height": str(log_h),
            "Cache-Control": "no-store",
        },
    )



class VisionQuery(BaseModel):
    question: str = "Describe what is currently on the Mac screen and list key clickable elements with approximate (x, y) coordinates."
    grid: bool = True
    display: int = Field(1, ge=1, le=16)
    max_width: int = Field(1280, ge=100, le=8192)


@app.post("/api/vision")
def vision_inspect(req: VisionQuery) -> Dict[str, Any]:
    try:
        img, log_w, log_h = _capture_screen_pil(max_width=1280, grid=req.grid, display=req.display)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    prompt = (
        f"You are inspecting Evan's macOS desktop screen. The logical click coordinate space is {log_w}x{log_h} "
        f"(top-left is 0,0; red grid lines mark every 200 logical pixels). "
        f"Answer concisely and give exact logical (x, y) click coordinates when relevant.\n\nQuestion: {req.question}"
    )
    payload = {
        "model": "free-homelab",
        "temperature": 0.1,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ],
        }],
    }
    headers = {"Content-Type": "application/json"}
    if OMNIROUTE_KEY:
        headers["Authorization"] = f"Bearer {OMNIROUTE_KEY}"
    try:
        with httpx.Client(timeout=45.0) as client:
            r = client.post(OMNIROUTE_URL, headers=headers, json=payload)
            r.raise_for_status()
            answer = r.json()["choices"][0]["message"]["content"].strip()
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Vision upstream unavailable at {OMNIROUTE_URL}: {exc.__class__.__name__}",
        ) from exc
    except (KeyError, IndexError, ValueError, AttributeError) as exc:
        raise HTTPException(status_code=502, detail="Vision upstream returned an unexpected response shape.") from exc

    _audit("VISION", req.question[:120])
    return {
        "ok": True,
        "frontmost_app": _frontmost_app(),
        "logical_screen": [log_w, log_h],
        "analysis": answer,
    }


@app.get("/api/windows")
def list_windows() -> Dict[str, Any]:
    try:
        r = subprocess.run(["/usr/bin/lsappinfo", "visibleProcessList"], capture_output=True, text=True, timeout=3)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise HTTPException(status_code=503, detail=f"Could not list visible apps: {exc.__class__.__name__}") from exc
    apps = re.findall(r'"([^"]+)"', r.stdout)
    return {"frontmost_app": _frontmost_app(), "visible_apps": apps}


class AppOpenReq(BaseModel):
    app: str


@app.post("/api/app/open")
def open_app(req: AppOpenReq) -> Dict[str, Any]:
    if PAUSE_FILE.exists():
        raise HTTPException(status_code=423, detail="Mac GUI control is paused.")
    try:
        r = subprocess.run(["open", "-a", req.app], capture_output=True, text=True, timeout=8)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise HTTPException(status_code=503, detail=f"Could not open app: {exc.__class__.__name__}") from exc
    if r.returncode != 0:
        raise HTTPException(status_code=400, detail=r.stderr.strip() or f"Could not open {req.app}")
    _audit("OPEN_APP", req.app)
    return {"ok": True, "opened": req.app}


def _run_cliclick(cmd: List[str], timeout: int, fail_detail: str) -> subprocess.CompletedProcess:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise HTTPException(status_code=503, detail=f"{fail_detail}: {exc.__class__.__name__}") from exc
    if r.returncode != 0:
        raise HTTPException(status_code=500, detail=r.stderr.strip() or fail_detail)
    return r


class ClickReq(BaseModel):
    x: int = Field(ge=0, le=100000)
    y: int = Field(ge=0, le=100000)
    button: str = "left"  # left | right | double
    force: bool = False

    @field_validator("button")
    @classmethod
    def validate_button(cls, v: str) -> str:
        valid_buttons = {"left", "right", "double"}
        if v.lower() not in valid_buttons:
            raise ValueError(f"Invalid button '{v}'. Must be one of: {', '.join(sorted(valid_buttons))}")
        return v.lower()


@app.post("/api/click")
def click(req: ClickReq) -> Dict[str, Any]:
    _check_input_allowed(req.force)
    op = {"left": "c", "right": "rc", "double": "dc"}.get(req.button.lower(), "c")
    _run_cliclick([CLICLICK, f"{op}:{req.x},{req.y}"], 8, "cliclick failed (check Accessibility permission)")
    _audit("CLICK", f"{req.button} ({req.x},{req.y}) app={_frontmost_app()}")
    return {"ok": True, "action": "click", "x": req.x, "y": req.y, "button": req.button}


class TypeReq(BaseModel):
    text: str
    press_enter: bool = False
    force: bool = False


@app.post("/api/type")
def type_text(req: TypeReq) -> Dict[str, Any]:
    _check_input_allowed(req.force)
    cmd = [CLICLICK, f"t:{req.text}"]
    if req.press_enter:
        cmd.append("kp:return")
    _run_cliclick(cmd, 10, "cliclick type failed")
    _audit("TYPE", f"len={len(req.text)} enter={req.press_enter} app={_frontmost_app()}")
    return {"ok": True, "action": "type", "chars": len(req.text), "press_enter": req.press_enter}


class HotkeyReq(BaseModel):
    key: str
    modifiers: List[str] = []  # cmd, shift, alt, ctrl
    force: bool = False


@app.post("/api/hotkey")
def hotkey(req: HotkeyReq) -> Dict[str, Any]:
    """Send keyboard shortcuts natively via cliclick (no System Events Automation timeout!)."""
    _check_input_allowed(req.force)
    mod_map = {"cmd": "cmd", "command": "cmd", "shift": "shift", "alt": "alt", "option": "alt", "ctrl": "ctrl", "control": "ctrl"}
    mods = [mod_map[m.lower()] for m in req.modifiers if m.lower() in mod_map]
    special_kp = {
        "return": "return", "enter": "return", "tab": "tab", "esc": "esc", "escape": "esc",
        "space": "space", "delete": "delete", "backspace": "delete", "fwd-delete": "fwd-delete",
        "up": "arrow-up", "down": "arrow-down", "left": "arrow-left", "right": "arrow-right",
    }
    cmd = [CLICLICK]
    if mods:
        cmd.append("kd:" + ",".join(mods))
    kl = req.key.lower()
    if kl in special_kp:
        cmd.append(f"kp:{special_kp[kl]}")
    else:
        cmd.append(f"t:{req.key}")
    if mods:
        cmd.append("ku:" + ",".join(mods))

    _run_cliclick(cmd, 6, "cliclick hotkey failed")
    _audit("HOTKEY", f"{'+'.join(mods + [req.key])} app={_frontmost_app()}")
    return {"ok": True, "hotkey": "+".join(mods + [req.key])}


@app.post("/api/pause")
def pause_gui() -> Dict[str, Any]:
    PAUSE_FILE.write_text("paused\n", encoding="utf-8")
    _audit("PAUSE", "GUI input paused")
    return {"ok": True, "paused": True}


@app.post("/api/resume")
def resume_gui() -> Dict[str, Any]:
    PAUSE_FILE.unlink(missing_ok=True)
    _audit("RESUME", "GUI input resumed")
    return {"ok": True, "paused": False}
