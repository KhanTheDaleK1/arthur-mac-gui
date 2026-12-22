# MVP Descriptor: arthur-mac-gui

> **Scope Guardrail for Autonomous Agents (Grace / Eddi / A.R.T.H.U.R.):** Stay strictly within this MVP. Do not invent out-of-scope features or bloat.

## Core MVP
FastAPI macOS GUI control service + native C launcher (`launcher.c`) for screenshots, OmniRoute vision Q&A, `cliclick` input, and pause kill-switch.

## In-Scope
Screenshot/input API endpoints, `ARTHUR_API_TOKEN` auth hardening, C launcher path resolution, and `pytest` coverage.

## Out-of-Scope / Guardrails
Turning into a general remote-desktop app or removing the pause kill-switch / auth guardrails.

## Primary Verification
`.venv/bin/pytest -q`
