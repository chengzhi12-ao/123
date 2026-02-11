#!/bin/sh
set -e

export AG_CONFIG_DIR="${AG_CONFIG_DIR:-/app/config_docker}"
export AG_EVIDENCE_DIR="${AG_EVIDENCE_DIR:-/tmp/evidence}"

mkdir -p "$AG_EVIDENCE_DIR"

cd /app/deepsearch

python main.py &
DEEPSEARCH_PID=$!

echo "deepsearch pid=$DEEPSEARCH_PID"

i=0
until curl -sf http://127.0.0.1:8000/health >/dev/null 2>&1; do
  i=$((i+1))
  if [ $i -ge 60 ]; then
    echo "deepsearch health not ready" >&2
    exit 1
  fi
  sleep 1
done

echo "deepsearch health ready"

cd /app
exec python -m src.main
