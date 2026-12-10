#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

UV_BIN="${REPO_ROOT}/.venv/bin/uv"
if [[ ! -x "$UV_BIN" ]]; then
  UV_BIN="$(command -v uv || true)"
fi
if [[ -z "$UV_BIN" ]]; then
  echo "ERROR: uv not found. Install it with: pip install uv" >&2
  exit 1
fi

"$UV_BIN" pip compile pyproject.toml --universal --generate-hashes --python-version 3.11 -o requirements.lock
"$UV_BIN" pip compile pyproject.toml --extra dev --universal --generate-hashes --python-version 3.11 -o requirements-dev.lock
echo "Updated hash-pinned requirements.lock and requirements-dev.lock"
