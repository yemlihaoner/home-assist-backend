#!/usr/bin/env bash
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/Library/Android/sdk/platform-tools:$PATH"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PORT="${HOME_ASSIST_PORT:-8000}"

if ! command -v docker >/dev/null 2>&1; then
  echo "ERROR: docker CLI not found on PATH (/opt/homebrew/bin/docker)." >&2
  exit 1
fi

if ! docker info >/dev/null 2>&1; then
  echo "ERROR: Docker daemon is not running. Start Docker Desktop / OrbStack / Colima first." >&2
  exit 1
fi

echo "Building and starting Home Assist backend in Docker..."
cd "$BACKEND_DIR"
docker compose up -d --build

echo "Waiting for http://127.0.0.1:${PORT}/health ..."
for _ in $(seq 1 60); do
  if curl -sf "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
    echo "Backend is healthy on http://127.0.0.1:${PORT}"
    break
  fi
  sleep 0.5
done

if ! curl -sf "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
  echo "ERROR: Backend did not become healthy within 30s. Check: docker compose logs" >&2
  exit 1
fi

# Forward port 8000 to every connected Android device (USB or ADB Wi-Fi)
if command -v adb >/dev/null 2>&1; then
  while read -r serial state _; do
    if [[ "$state" == "device" ]]; then
      echo "Setting adb reverse tcp:${PORT} -> tcp:${PORT} on ${serial}"
      adb -s "$serial" reverse "tcp:${PORT}" "tcp:${PORT}" || true
    fi
  done < <(adb devices | tail -n +2)
fi
