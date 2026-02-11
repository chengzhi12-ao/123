# Agent-Guardian

## Quick Start

1. Install dependencies

```bash
pip install -r requirements.txt
```

2. Configure

- `config/global.yaml`
- add one service yaml per service in `config/`

Service config schema (per service YAML):

```yaml
service_name: "lightrag"

health_check:
  url: "http://127.0.0.1:8000/health"
  method: "GET"
  timeout: 10
  retry_count: 3

process_match:
  port: 8000
  cmd_keyword: "lightrag"

actions:
  start_command: "python main.py"
  stop_signal: "SIGKILL"

thresholds:
  cpu_percent: 95
  memory_percent: 90
  gpu_memory_percent: 95
  disk_free_percent_min: 5
  error_burst_5m: 50
```

3. Run

```bash
set AG_CONFIG_DIR=%CD%\config
python -m src.main
```

## ECS (Sidecar)

- Ensure `shareProcessNamespace: true`
- Run Guardian in the same Task, same network namespace

## document_service health sidecar

```bash
uvicorn src.sidecars.doc_svc_health:app --host 0.0.0.0 --port 18080
```

Environment:

- `DOCSVC_CMD_KEYWORDS=document_service`
- `DOCSVC_IO_WINDOW_SECONDS=600`

Guardian env:

- `AG_CONFIG_DIR=/path/to/config`
- `AG_EVIDENCE_DIR=./evidence`
- `AG_GPU_RESET_CMD=nvidia-smi --gpu-reset`
