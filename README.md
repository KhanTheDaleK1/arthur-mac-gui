# arthur-mac-gui

This project provides a FastAPI-based control service for macOS, allowing for remote GUI inspection and control.

## Prerequisites
- macOS
- Python 3.9+
- `cliclick` installed at `/opt/homebrew/bin/cliclick`

## Setup
1. Clone the repository.
2. Create and activate a virtual environment:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```
3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
4. Compile the launcher:
   ```bash
   gcc -o launcher launcher.c
   ```

## Running
Run the compiled launcher:
```bash
./launcher
```
This will start the FastAPI service on `http://0.0.0.0:8094`.
