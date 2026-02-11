"""Mock service for Guardian testing.

Supports:
- Configurable service name and port via env / CLI args.
- File-based fault injection: touch /tmp/<service_name>_fail.txt -> returns 500.
- active_tasks simulation via /tmp/<service_name>_tasks.txt (write a number).
- CPU spike simulation via POST /inject/cpu_spike.
- Standard Health API contract matching the Guardian spec.

Usage:
    python tests/mock_service.py --name deepsearch --port 8001
    # or via env:
    SERVICE_NAME=deepsearch PORT=8001 python tests/mock_service.py
"""
from __future__ import annotations

import argparse
import multiprocessing
import os
import random
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI()

SERVICE_NAME: str = os.environ.get("SERVICE_NAME", "mock")
FAIL_FILE: Path = Path(f"/tmp/{SERVICE_NAME}_fail.txt")
TASKS_FILE: Path = Path(f"/tmp/{SERVICE_NAME}_tasks.txt")
VRAM_FILE: Path = Path(f"/tmp/{SERVICE_NAME}_vram.txt")

_cpu_workers: list[multiprocessing.Process] = []


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _read_file_int(path: Path, default: int = 0) -> int:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except Exception:
        return default


def _cpu_burn() -> None:
    """Burn CPU in a tight loop until killed."""
    while True:
        _ = sum(i * i for i in range(10_000))


# ---------------------------------------------------------------------------
# Health API (matches Guardian spec)
# ---------------------------------------------------------------------------

@app.get("/health")
def health() -> JSONResponse:
    active_tasks = _read_file_int(TASKS_FILE, default=random.randint(0, 2))
    vram_used_mb = _read_file_int(VRAM_FILE, default=1024)

    if FAIL_FILE.exists():
        return JSONResponse(
            status_code=500,
            content={
                "status": "unhealthy",
                "service": SERVICE_NAME,
                "active_tasks": active_tasks,
                "vram_used_mb": vram_used_mb,
            },
        )

    return JSONResponse(
        status_code=200,
        content={
            "status": "healthy",
            "service": SERVICE_NAME,
            "active_tasks": active_tasks,
            "vram_used_mb": vram_used_mb,
        },
    )


# ---------------------------------------------------------------------------
# Fault injection endpoints
# ---------------------------------------------------------------------------

@app.post("/inject/fail")
def inject_fail() -> dict:
    """Create the fail file so /health returns 500."""
    FAIL_FILE.write_text("1", encoding="utf-8")
    return {"ok": True, "state": "failing"}


@app.post("/inject/recover")
def inject_recover() -> dict:
    """Remove the fail file so /health returns 200 healthy."""
    try:
        FAIL_FILE.unlink()
    except FileNotFoundError:
        pass
    return {"ok": True, "state": "healthy"}


@app.post("/inject/set_tasks")
def inject_set_tasks(count: int = 5) -> dict:
    """Set the active_tasks value returned by /health."""
    TASKS_FILE.write_text(str(count), encoding="utf-8")
    return {"ok": True, "active_tasks": count}


@app.post("/inject/set_vram")
def inject_set_vram(mb: int = 4096) -> dict:
    """Set the vram_used_mb value returned by /health."""
    VRAM_FILE.write_text(str(mb), encoding="utf-8")
    return {"ok": True, "vram_used_mb": mb}


@app.post("/inject/cpu_spike")
def inject_cpu_spike(workers: int = 2, duration: int = 30) -> dict:
    """Spawn CPU-burning worker processes for *duration* seconds."""
    global _cpu_workers
    for w in _cpu_workers:
        if w.is_alive():
            w.terminate()
    _cpu_workers.clear()

    for _ in range(workers):
        p = multiprocessing.Process(target=_cpu_burn, daemon=True)
        p.start()
        _cpu_workers.append(p)

    # schedule a cleanup after *duration* seconds (best-effort via a thread)
    import threading

    def _cleanup() -> None:
        time.sleep(duration)
        for w in _cpu_workers:
            if w.is_alive():
                w.terminate()

    threading.Thread(target=_cleanup, daemon=True).start()
    return {"ok": True, "workers": workers, "duration": duration}


@app.post("/inject/hang")
def inject_hang() -> dict:
    """Block the current worker thread to simulate a hang."""
    time.sleep(3600)
    return {"ok": True}


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    global SERVICE_NAME, FAIL_FILE, TASKS_FILE, VRAM_FILE

    parser = argparse.ArgumentParser(description="Mock service for Guardian testing")
    parser.add_argument("--name", default=os.environ.get("SERVICE_NAME", "mock"), help="Service name")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8001")), help="Listen port")
    parser.add_argument("--host", default="0.0.0.0", help="Listen host")
    args = parser.parse_args()

    SERVICE_NAME = args.name
    FAIL_FILE = Path(f"/tmp/{SERVICE_NAME}_fail.txt")
    TASKS_FILE = Path(f"/tmp/{SERVICE_NAME}_tasks.txt")
    VRAM_FILE = Path(f"/tmp/{SERVICE_NAME}_vram.txt")

    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
