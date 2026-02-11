from __future__ import annotations

import os
import time
from collections import deque

import psutil
from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI()
WINDOW_SECONDS = int(os.environ.get("DOCSVC_IO_WINDOW_SECONDS", "600"))
KEYWORDS = [k for k in os.environ.get("DOCSVC_CMD_KEYWORDS", "document_service").split(",") if k]
SERVICE_NAME = os.environ.get("DOCSVC_SERVICE_NAME", "document_service")

_events = deque()


def _find_pid() -> int | None:
    for p in psutil.process_iter(attrs=["pid", "cmdline"]):
        try:
            cmd = " ".join(p.info.get("cmdline") or [])
            if all(k in cmd for k in KEYWORDS):
                return int(p.info["pid"])
        except Exception:
            continue
    return None


@app.get("/health")
def health():
    pid = _find_pid()
    if pid is None:
        return JSONResponse(
            status_code=500,
            content={
                "status": "unhealthy",
                "reason": "process_missing",
                "service": SERVICE_NAME,
                "service_name": SERVICE_NAME,
                "active_tasks": 0,
            },
        )

    try:
        p = psutil.Process(pid)
        cpu_percent = float(p.cpu_percent(interval=0.0))
        io = p.io_counters() if hasattr(p, "io_counters") else None
        total = (io.read_bytes + io.write_bytes) if io else 0
    except Exception:
        return JSONResponse(
            status_code=500,
            content={
                "status": "unhealthy",
                "reason": "io_read_failed",
                "pid": pid,
                "service": SERVICE_NAME,
                "service_name": SERVICE_NAME,
                "active_tasks": 0,
            },
        )

    now = time.time()
    _events.append((now, total, cpu_percent))
    while _events and _events[0][0] < now - WINDOW_SECONDS:
        _events.popleft()

    if len(_events) >= 2:
        stalled_io = _events[-1][1] == _events[0][1]
        stalled_cpu = all(e[2] == 0.0 for e in _events)
        if stalled_io and stalled_cpu:
            return JSONResponse(
                status_code=500,
                content={
                    "status": "unhealthy",
                    "reason": "io_stalled_cpu_idle",
                    "pid": pid,
                    "window_seconds": WINDOW_SECONDS,
                    "service": SERVICE_NAME,
                    "service_name": SERVICE_NAME,
                    "active_tasks": 0,
                },
            )

    return {
        "status": "healthy",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "service": SERVICE_NAME,
        "service_name": SERVICE_NAME,
        "active_tasks": 0,
        "details": {"pid": pid},
    }
