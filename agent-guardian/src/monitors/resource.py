from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Optional

import psutil


@dataclass
class ResourceStat:
    cpu_percent: float
    memory_percent: float


def get_resource_stat() -> ResourceStat:
    cpu = psutil.cpu_percent(interval=None)
    mem = psutil.virtual_memory().percent
    return ResourceStat(cpu_percent=cpu, memory_percent=mem)


@dataclass
class GpuStat:
    ok: bool
    memory_used_mb: Optional[int]
    memory_total_mb: Optional[int]
    memory_percent: Optional[float]
    error: Optional[str]


def get_gpu_stat() -> GpuStat:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            stderr=subprocess.STDOUT,
            timeout=2,
            text=True,
        ).strip()
        if not out:
            return GpuStat(ok=False, memory_used_mb=None, memory_total_mb=None, memory_percent=None, error="empty")
        first = out.splitlines()[0]
        used_s, total_s = [x.strip() for x in first.split(",")]
        used = int(used_s)
        total = int(total_s)
        percent = (used / total) * 100 if total else None
        return GpuStat(ok=True, memory_used_mb=used, memory_total_mb=total, memory_percent=percent, error=None)
    except FileNotFoundError:
        return GpuStat(ok=False, memory_used_mb=None, memory_total_mb=None, memory_percent=None, error="nvidia-smi not found")
    except subprocess.CalledProcessError as e:
        msg = (e.output or "").strip() or str(e)
        return GpuStat(ok=False, memory_used_mb=None, memory_total_mb=None, memory_percent=None, error=msg)
    except Exception as e:
        return GpuStat(ok=False, memory_used_mb=None, memory_total_mb=None, memory_percent=None, error=str(e))
