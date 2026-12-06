#!/usr/bin/env bash
# Quick local health probe (no auth needed for /health).
set -euo pipefail
PORT="${BRIDGE_PORT:-8765}"
curl -fsS -m 5 "http://127.0.0.1:${PORT}/health" && echo
