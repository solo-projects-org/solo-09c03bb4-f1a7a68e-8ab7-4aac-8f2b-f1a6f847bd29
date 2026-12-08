#!/usr/bin/env bash
set -euo pipefail

mkdir -p /data

if [ ! -f "${APP_DB_PATH:-/data/archive.db}" ]; then
  echo "[entrypoint] 未发现数据库，生成合成种子数据 -> ${APP_DB_PATH:-/data/archive.db}"
  python -m tools.seed_data --db "${APP_DB_PATH:-/data/archive.db}" --jsonl /data/sample_trials.jsonl
fi

exec "$@"
