# arthur-mac-gui

A.R.T.H.U.R. macOS GUI control service: a small FastAPI app that lets a trusted
LAN client inspect and drive this Mac's screen — screenshots (with an optional
coordinate grid), vision Q&A via a local OmniRoute endpoint, mouse/keyboard
input via `cliclick`, and a pause kill-switch. The native `launcher` binary
resolves the app directory via `_NSGetExecutablePath`, fixes `PATH`, and spawns
`.venv/bin/uvicorn`.

> ⚠️ **Security: this service can click, type, and screenshot your Mac.**
> By default it binds `0.0.0.0` with **no authentication** — anyone who can
> reach the port on your network can drive the GUI. Only run it on a trusted
> LAN, and strongly consider setting `ARTHUR_API_TOKEN` (below) and/or
> `HOST=127.0.0.1` if remote access isn't needed.

## Prerequisites

- macOS (Apple Silicon or Intel)
- Python 3.9+
- [`cliclick`](https://www.breaksmith.com/cliclick/) — `brew install cliclick`
  (default path `/opt/homebrew/bin/cliclick`; override with `CLICLICK_PATH`)
- macOS permissions for the process running the service:
  - **Screen Recording** (screenshots / vision)
  - **Accessibility** (click/type/hotkey via cliclick)
- Optional: an [OmniRoute](https://omniroute.ai)-compatible endpoint for
  `/api/vision` (default `http://127.0.0.1:20128/v1/chat/completions`)

## Setup

```bash
git clone <this-repo> arthur-mac-gui && cd arthur-mac-gui
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt          # runtime deps
pip install -r requirements-dev.txt      # + pytest (for tests only)
gcc -Wall -Wextra -o launcher launcher.c # native launcher (Mach-O binary, not tracked in git)
```

## Running

```bash
./launcher            # binds 0.0.0.0:8094 by default
PORT=9000 HOST=127.0.0.1 ARTHUR_API_TOKEN=change-me ./launcher
```

Or directly with uvicorn:

```bash
.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8094
```

Interactive docs: `http://<host>:8094/docs` · Health: `GET /api/health?check_screen=true`

## C Launcher
`launcher.c` acts as a thin native wrapper. It is compiled to the `launcher` binary and resolves the executable's absolute directory via `_NSGetExecutablePath`, prepends it to `PATH` (ensuring `cliclick` and other tools in the same directory are found), and invokes `.venv/bin/uvicorn` to start the FastAPI server. This ensures the service runs within the correct virtual environment context regardless of where it is launched from.


## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `PORT` | `8094` | Launcher uvicorn port |
| `HOST` | `0.0.0.0` | Launcher bind address (set `127.0.0.1` for local-only) |
| `ARTHUR_API_TOKEN` | *(unset)* | If set, all endpoints except `/api/health` require header `X-API-Key: <token>` (401 otherwise) |
| `CLICLICK_PATH` | `/opt/homebrew/bin/cliclick` | Path to cliclick binary |
| `OMNIROUTE_URL` | `http://127.0.0.1:20128/v1/chat/completions` | Vision LLM endpoint |
| `OMNIROUTE_KEY` | *(empty)* | Bearer key for the vision endpoint (sent only if set) |
| `PROTECTED_APPS` | `keychain access,passwords,1password,bitwarden,system settings,system preferences` | Comma-separated frontmost-app names that block input (403) unless `force: true` |
| `ARTHUR_BASE_DIR` | cwd | Where `audit.log` and the `GUI_PAUSED` flag live |

## API

| Endpoint | Description |
|---|---|
| `GET /` | Service pointer JSON |
| `GET /api/health?check_screen=` | Status: paused flag, cliclick presence, frontmost app, logical screen size; `check_screen=true` also probes Screen Recording permission |
| `GET /api/screenshot?max_width=&grid=&display=` | JPEG screenshot; `X-Screen-Width/Height` headers give logical points. `grid=true` overlays a coordinate grid (major lines every 200 logical px) |
| `POST /api/vision` | `{question, grid, display}` → sends a gridded screenshot to the vision LLM, returns `{analysis, frontmost_app, logical_screen}`. Upstream down → **503** |
| `GET /api/windows` | `{frontmost_app, visible_apps}` |
| `POST /api/app/open` | `{app}` → `open -a <app>` |
| `POST /api/click` | `{x, y, button: left\|right\|double, force}` (coords ≥ 0) |
| `POST /api/input/click` | Alias for `POST /api/click` |
| `POST /api/type` | `{text, press_enter, force}` |
| `POST /api/hotkey` | `{key, modifiers: [cmd, shift, alt, ctrl], force}` |
| `POST /api/pause` / `POST /api/resume` | Create/remove `GUI_PAUSED`; while paused, input endpoints return **423** |

Input endpoints check the pause flag and protected-apps list first
(`force: true` bypasses the protected-app check, never the pause flag).
All actions are appended to `audit.log` in `ARTHUR_BASE_DIR` (typed text is
logged by length only).

## Verification

To verify the service and API endpoints, run the pytest suite:

```bash
.venv/bin/pytest -v
```

This runs the full test suite covering API validation, authentication, and service functionality (mocking external OS calls for safety).


## Troubleshooting

- **503 on screenshot/vision** — grant Screen Recording to the terminal /
  launcher's parent app, then restart. `GET /api/health?check_screen=true`
  reports the exact error.
- **500 on click/type** — grant Accessibility permission to cliclick's parent
  process; check `cliclick_installed` in `/api/health`.
- **403 on input** — a protected app (see `PROTECTED_APPS`) is frontmost;
  switch apps or pass `force: true` deliberately.
- **423 Locked** — remove the pause flag: `POST /api/resume` or `rm GUI_PAUSED`.
- **401 Unauthorized** — `ARTHUR_API_TOKEN` is set; send `X-API-Key: <token>`.

## Layout

- `app.py` — FastAPI service (all endpoints, guards, audit log)
- `launcher.c` — native launcher: resolves exe dir, sets `PATH`, spawns uvicorn, propagates exit code
- `test_app.py` — pytest suite
- `requirements.txt` / `requirements-dev.txt` — runtime / test dependencies (pinned)
