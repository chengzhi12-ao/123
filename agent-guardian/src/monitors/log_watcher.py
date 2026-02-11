from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Iterable, Optional


@dataclass
class LogBurst:
    count: int
    window_seconds: int


class LogWatcher:
    def __init__(
        self,
        path: str,
        keywords: Iterable[str] = ("ERROR", "Traceback"),
        window_seconds: int = 300,
    ) -> None:
        self._path = path
        self._keywords = tuple(keywords)
        self._window_seconds = window_seconds
        self._offset = 0
        self._events: list[float] = []

    def poll(self) -> Optional[LogBurst]:
        if not self._path or not os.path.exists(self._path):
            return None

        try:
            with open(self._path, "rb") as f:
                f.seek(self._offset)
                data = f.read()
                self._offset = f.tell()
        except Exception:
            return None

        now = time.time()
        for line in data.splitlines():
            s = line.decode(errors="ignore")
            if any(k in s for k in self._keywords):
                self._events.append(now)

        cutoff = now - self._window_seconds
        self._events = [t for t in self._events if t >= cutoff]
        return LogBurst(count=len(self._events), window_seconds=self._window_seconds)
