from __future__ import annotations

import shutil
from dataclasses import dataclass


@dataclass
class DiskStat:
    total: int
    used: int
    free: int
    free_percent: float


def get_disk_stat(path: str) -> DiskStat:
    du = shutil.disk_usage(path)
    free_percent = (du.free / du.total) * 100 if du.total else 0.0
    return DiskStat(total=du.total, used=du.used, free=du.free, free_percent=free_percent)
