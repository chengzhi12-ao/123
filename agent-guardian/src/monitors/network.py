from __future__ import annotations

import asyncio
import json
import time
import socket
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Optional

import httpx


@dataclass
class HttpCheckResult:
    ok: bool
    status_code: Optional[int]
    error: Optional[str]
    latency_ms: Optional[float]
    body: Optional[dict[str, Any]] = None


async def http_health_check(url: str, timeout_seconds: float, method: str = "GET") -> HttpCheckResult:
    try:
        t0 = time.perf_counter()
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            m = (method or "GET").upper()
            if m == "GET":
                r = await client.get(url)
            elif m == "POST":
                r = await client.post(url)
            elif m == "HEAD":
                r = await client.head(url)
            else:
                r = await client.request(m, url)
        latency_ms = (time.perf_counter() - t0) * 1000.0

        if r.status_code != 200:
            resp_body = None
            try:
                d = r.json()
                if isinstance(d, dict):
                    resp_body = d
            except Exception:
                pass
            return HttpCheckResult(
                ok=False,
                status_code=r.status_code,
                error=f"http_status_{r.status_code}",
                latency_ms=latency_ms,
                body=resp_body,
            )

        try:
            data = r.json()
        except Exception:
            try:
                json.loads(r.text)
            except Exception as e:
                return HttpCheckResult(
                    ok=False,
                    status_code=r.status_code,
                    error=f"invalid_json: {e}",
                    latency_ms=latency_ms,
                    body=None,
                )
            return HttpCheckResult(
                ok=False,
                status_code=r.status_code,
                error="invalid_json",
                latency_ms=latency_ms,
                body=None,
            )

        if not isinstance(data, dict):
            return HttpCheckResult(
                ok=False,
                status_code=r.status_code,
                error="invalid_body_type",
                latency_ms=latency_ms,
                body=None,
            )

        status = str(data.get("status", "")).lower()
        if status != "healthy":
            return HttpCheckResult(
                ok=False,
                status_code=r.status_code,
                error=f"unhealthy_status:{status or 'missing'}",
                latency_ms=latency_ms,
                body=data,
            )

        return HttpCheckResult(ok=True, status_code=r.status_code, error=None, latency_ms=latency_ms, body=data)
    except httpx.TimeoutException as e:
        return HttpCheckResult(ok=False, status_code=None, error=f"timeout:{e}", latency_ms=None, body=None)
    except Exception as e:
        return HttpCheckResult(ok=False, status_code=None, error=str(e), latency_ms=None, body=None)


def dns_resolve(host: str) -> bool:
    try:
        socket.getaddrinfo(host, None)
        return True
    except Exception:
        return False


async def ping(host: str, timeout_seconds: int = 2) -> bool:
    if sys.platform.startswith("win"):
        cmd = ["ping", "-n", "1", "-w", str(timeout_seconds * 1000), host]
    else:
        cmd = ["ping", "-c", "1", "-W", str(timeout_seconds), host]

    try:
        p = await asyncio.create_subprocess_exec(*cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        await asyncio.wait_for(p.communicate(), timeout=timeout_seconds + 1)
        return p.returncode == 0
    except Exception:
        return False
