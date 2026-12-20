#!/usr/bin/env bash
set -euo pipefail

VOICE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VOICE_PORT="${SERAPH_VOICE_PORT:-7221}"

export CUDA_VISIBLE_DEVICES=""
export ORT_DISABLE_ALL_ACCELERATORS="1"
export ONNX_PROVIDER="CPUExecutionProvider"

exec uv run --project "$VOICE_DIR" uvicorn server:app \
  --app-dir "$VOICE_DIR" \
  --host 127.0.0.1 \
  --port "$VOICE_PORT"
