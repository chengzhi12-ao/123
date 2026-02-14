from __future__ import annotations

import subprocess
import time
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


@dataclass
class ProcessUsage:
    pid: int
    ppid: Optional[int]
    name: str
    rss_mb: Optional[float]
    vms_mb: Optional[float]
    cpu_percent: Optional[float]
    gpu_mem_mb: Optional[int]
    cmdline: Optional[str]


def get_gpu_mem_by_pid() -> dict[int, int]:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-compute-apps=pid,used_memory",
                "--format=csv,noheader,nounits",
            ],
            stderr=subprocess.STDOUT,
            timeout=2,
            text=True,
        ).strip()
    except Exception:
        return {}

    m: dict[int, int] = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
            used = int(float(parts[1]))
            m[pid] = int(m.get(pid, 0)) + used
        except Exception:
            continue
    return m


def get_process_tree_usage(
    root_pid: int,
    *,
    prev_cpu_times: Optional[dict[int, float]] = None,
    prev_ts: Optional[float] = None,
    now_ts: Optional[float] = None,
    include_root: bool = True,
) -> tuple[list[ProcessUsage], dict[int, float], float]:
    now = float(now_ts if now_ts is not None else time.time())

    p = psutil.Process(root_pid)
    procs = p.children(recursive=True)
    if include_root:
        procs = [p] + procs

    gpu_by_pid = get_gpu_mem_by_pid()
    cur_cpu_times: dict[int, float] = {}
    usages: list[ProcessUsage] = []

    dt = None
    if prev_ts is not None:
        dt = max(now - float(prev_ts), 1e-6)

    for proc in procs:
        try:
            pid = int(proc.pid)
            times = proc.cpu_times()
            cpu_total = float(getattr(times, "user", 0.0) + getattr(times, "system", 0.0))
            cur_cpu_times[pid] = cpu_total

            mem = proc.memory_info() if hasattr(proc, "memory_info") else None
            rss_mb = (float(mem.rss) / (1024 * 1024)) if mem and hasattr(mem, "rss") else None
            vms_mb = (float(mem.vms) / (1024 * 1024)) if mem and hasattr(mem, "vms") else None

            cpu_percent = None
            if prev_cpu_times is not None and dt is not None:
                prev = prev_cpu_times.get(pid)
                if prev is not None:
                    cpu_percent = ((cpu_total - float(prev)) / dt) * 100.0

            cmdline = None
            try:
                cmdline = " ".join(proc.cmdline())
            except Exception:
                cmdline = None

            usages.append(
                ProcessUsage(
                    pid=pid,
                    ppid=int(proc.ppid()) if hasattr(proc, "ppid") else None,
                    name=str(proc.name() if hasattr(proc, "name") else ""),
                    rss_mb=rss_mb,
                    vms_mb=vms_mb,
                    cpu_percent=cpu_percent,
                    gpu_mem_mb=gpu_by_pid.get(pid),
                    cmdline=cmdline,
                )
            )
        except psutil.NoSuchProcess:
            continue
        except Exception:
            continue

    usages.sort(key=lambda u: ((u.gpu_mem_mb or 0), (u.rss_mb or 0.0)), reverse=True)
    return usages, cur_cpu_times, now
