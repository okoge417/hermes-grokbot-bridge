#!/usr/bin/env bash
# Launcher: load .env, then start the bridge. Used by the launchd/systemd units.
set -euo pipefail
cd "$(dirname "$0")"
set -a
# shellcheck disable=SC1091
[ -f .env ] && source .env
set +a
PY="${BRIDGE_PYTHON:-.venv/bin/python}"
exec "$PY" -m hermes_bridge
