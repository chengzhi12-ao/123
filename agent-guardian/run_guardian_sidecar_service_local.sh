#!/bin/sh
set -e

SERVICE_PROFILE="${SERVICE_PROFILE:-}"

BASE_CONFIG_DIR="${BASE_CONFIG_DIR:-}"
if [ -z "$BASE_CONFIG_DIR" ]; then
  if [ "$SERVICE_PROFILE" = "s3" ]; then
    BASE_CONFIG_DIR="/app/config_docker_s3"
  elif [ "$SERVICE_PROFILE" = "text" ]; then
    BASE_CONFIG_DIR="/app/config_docker_text"
  else
    BASE_CONFIG_DIR="/app/config_docker_s3"
  fi
fi

RUNTIME_CONFIG_DIR="${RUNTIME_CONFIG_DIR:-/tmp/config_runtime}"

export AG_CONFIG_DIR="${AG_CONFIG_DIR:-$RUNTIME_CONFIG_DIR}"
export AG_EVIDENCE_DIR="${AG_EVIDENCE_DIR:-/tmp/evidence}"

export SIDECAR_HOST="${SIDECAR_HOST:-0.0.0.0}"
export SIDECAR_PORT="${SIDECAR_PORT:-18080}"

export SERVICE_START_COMMAND="${SERVICE_START_COMMAND:-}"
export SERVICE_WORKDIR="${SERVICE_WORKDIR:-/app/service}"
export PROCESS_CMD_KEYWORD="${PROCESS_CMD_KEYWORD:-}"

if [ -z "$SERVICE_START_COMMAND" ]; then
  if [ "$SERVICE_PROFILE" = "text" ]; then
    SERVICE_START_COMMAND="python text_extraction_service.py"
  else
    SERVICE_START_COMMAND="python s3_watcher.py"
  fi
  export SERVICE_START_COMMAND
fi

if [ -z "$PROCESS_CMD_KEYWORD" ]; then
  if [ "$SERVICE_PROFILE" = "text" ]; then
    PROCESS_CMD_KEYWORD="text_extraction"
  else
    PROCESS_CMD_KEYWORD="s3_watcher"
  fi
  export PROCESS_CMD_KEYWORD
fi

if [ -z "${DOCSVC_SERVICE_NAME:-}" ]; then
  if [ "$SERVICE_PROFILE" = "text" ]; then
    export DOCSVC_SERVICE_NAME="text-extraction"
  else
    export DOCSVC_SERVICE_NAME="s3-watcher"
  fi
fi

if [ -z "${DOCSVC_CMD_KEYWORDS:-}" ]; then
  if [ "$SERVICE_PROFILE" = "text" ]; then
    export DOCSVC_CMD_KEYWORDS="text_extraction_service.py"
  else
    export DOCSVC_CMD_KEYWORDS="s3_watcher.py"
  fi
fi

mkdir -p "$AG_EVIDENCE_DIR"

rm -rf "$RUNTIME_CONFIG_DIR"
mkdir -p "$RUNTIME_CONFIG_DIR"
cp -r "$BASE_CONFIG_DIR"/* "$RUNTIME_CONFIG_DIR"/

python - <<'PY'
import os
from pathlib import Path

import yaml

cfg_dir = Path(os.environ["AG_CONFIG_DIR"]).resolve()

service_profile = os.environ.get("SERVICE_PROFILE", "")
if service_profile == "text":
    svc_yaml_name = "text_extraction.yaml"
else:
    svc_yaml_name = "s3_watcher.yaml"

svc_path = cfg_dir / svc_yaml_name
if not svc_path.exists():
    raise SystemExit(f"missing config: {svc_path}")

cfg = yaml.safe_load(svc_path.read_text(encoding="utf-8")) or {}

start_cmd = os.environ.get("SERVICE_START_COMMAND") or ""
workdir = os.environ.get("SERVICE_WORKDIR") or ""
cmd_keyword = os.environ.get("PROCESS_CMD_KEYWORD") or ""
sidecar_port = int(os.environ.get("SIDECAR_PORT", "18080"))

cfg.setdefault("health_check", {})
cfg["health_check"]["url"] = f"http://127.0.0.1:{sidecar_port}/health"

cfg.setdefault("actions", {})
if start_cmd:
    cfg["actions"]["start_command"] = start_cmd
if workdir:
    cfg["actions"]["working_dir"] = workdir

cfg.setdefault("process_match", {})
if cmd_keyword:
    cfg["process_match"]["cmd_keyword"] = cmd_keyword

svc_path.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
PY

/app/run_monitored_service.sh &
MONITORED_PID=$!

echo "monitored pid=$MONITORED_PID"

echo "starting sidecar on ${SIDECAR_HOST}:${SIDECAR_PORT}, keywords=${DOCSVC_CMD_KEYWORDS:-}" >&2
python -m uvicorn src.sidecars.doc_svc_health:app --host "$SIDECAR_HOST" --port "$SIDECAR_PORT" &
SIDECAR_PID=$!

echo "sidecar pid=$SIDECAR_PID" >&2

i=0
until curl -sf "http://127.0.0.1:${SIDECAR_PORT}/health" >/dev/null 2>&1; do
  i=$((i+1))
  if [ $i -ge 60 ]; then
    echo "sidecar health not ready" >&2
    exit 1
  fi
  sleep 1
done

echo "sidecar health ready" >&2

exec python -m src.main
