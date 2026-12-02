#!/bin/sh
set -eu

MODEL_PATH="/models/Qwen3-0.6B-Q4_K_M.gguf"

if [ -n "${MODEL_SHA256:-}" ]; then
    echo "${MODEL_SHA256}  ${MODEL_PATH}" | sha256sum -c -
fi

exec /app/llama-server "$@"
