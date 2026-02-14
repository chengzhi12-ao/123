from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

import psutil
from loguru import logger

from src.monitors.resource import get_process_tree_usage


@dataclass
class RestartSpec:
    start_command: str
    working_dir: str
    log_path: str = ""
    port: Optional[int] = None


class ProcessController:
    def __init__(self) -> None:
        self._restart_locks: dict[str, asyncio.Lock] = {}
        self._restart_counts: dict[str, int] = {}

    def get_restart_count(self, service_name: str) -> int:
        return int(self._restart_counts.get(service_name, 0))

    async def restart(self, service_name: str, pid: Optional[int], spec: RestartSpec) -> None:
        lock = self._restart_locks.setdefault(service_name, asyncio.Lock())
        async with lock:
            self._restart_counts[service_name] = int(self._restart_counts.get(service_name, 0)) + 1
            logger.warning(
                "restart requested service={} restart_count={} pid={}",
                service_name,
                self._restart_counts[service_name],
                pid,
            )
            if pid is not None:
                await self.capture_evidence(service_name=service_name, pid=pid, log_path=spec.log_path)
                await self.kill_process_tree(pid)
                await self.reset_environment(service_name=service_name)
                if spec.port:
                    await self._wait_port_release(spec.port)
            await self.start(spec)

    async def capture_evidence(self, service_name: str, pid: int, log_path: str = "", max_log_lines: int = 100) -> None:
        base_dir = Path(os.environ.get("AG_EVIDENCE_DIR", "./evidence"))
        try:
            base_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            return

        ts = time.strftime("%Y%m%d_%H%M%S", time.localtime())
        prefix = base_dir / f"{service_name}_{pid}_{ts}"

        try:
            p = psutil.Process(pid)
            info = {
                "pid": pid,
                "service": service_name,
                "create_time": getattr(p, "create_time", lambda: None)(),
                "cmdline": p.cmdline(),
                "cwd": p.cwd() if hasattr(p, "cwd") else None,
                "status": p.status() if hasattr(p, "status") else None,
                "cpu_percent": p.cpu_percent(interval=0.0),
                "memory_info": p.memory_info()._asdict() if hasattr(p, "memory_info") else None,
            }
            (prefix.with_suffix(".proc.txt")).write_text(str(info), encoding="utf-8")
        except Exception:
            pass

        try:
            usages, _, _ = get_process_tree_usage(pid, include_root=True)
            payload = [u.__dict__ for u in usages]
            (prefix.with_suffix(".proc_tree.json")).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

        if log_path:
            try:
                lp = Path(log_path)
                if lp.exists() and lp.is_file():
                    lines = lp.read_text(encoding="utf-8", errors="ignore").splitlines()
                    tail = "\n".join(lines[-max_log_lines:])
                    (prefix.with_suffix(".log_tail.txt")).write_text(tail, encoding="utf-8")
            except Exception:
                pass

        try:
            pyspy = shutil.which("py-spy")
            if pyspy:
                out = subprocess.run(
                    [pyspy, "dump", "-p", str(pid)],
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                (prefix.with_suffix(".pyspy.txt")).write_text(
                    (out.stdout or "") + "\n" + (out.stderr or ""),
                    encoding="utf-8",
                )
        except Exception:
            pass

    async def reset_environment(self, service_name: str) -> None:
        cmd = os.environ.get("AG_GPU_RESET_CMD", "").strip()
        if not cmd:
            return

        try:
            args = shlex.split(cmd, posix=os.name != "nt")
            logger.warning("reset environment for {}: {}", service_name, cmd)
            subprocess.run(args, capture_output=True, text=True, timeout=20)
        except Exception as e:
            logger.warning("reset environment failed for {} err={}", service_name, e)

    async def kill_process_tree(self, pid: int, term_timeout_seconds: float = 5.0) -> None:
        try:
            parent = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return

        children = parent.children(recursive=True)
        children = sorted(children, key=lambda x: len(x.parents()), reverse=True)
        for p in children:
            try:
                p.terminate()
            except psutil.NoSuchProcess:
                pass
            except Exception as e:
                logger.warning("terminate child failed pid={} err={}", p.pid, e)

        gone, alive = psutil.wait_procs(children, timeout=term_timeout_seconds)
        for p in alive:
            try:
                p.kill()
            except psutil.NoSuchProcess:
                pass
            except Exception as e:
                logger.warning("kill child failed pid={} err={}", p.pid, e)

        try:
            parent.terminate()
        except psutil.NoSuchProcess:
            return
        except Exception as e:
            logger.warning("terminate parent failed pid={} err={}", pid, e)

        try:
            parent.wait(timeout=term_timeout_seconds)
        except psutil.TimeoutExpired:
            try:
                parent.kill()
            except Exception as e:
                logger.warning("kill parent failed pid={} err={}", pid, e)

    @staticmethod
    async def _wait_port_release(port: int, timeout: float = 10.0, interval: float = 0.5) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if find_pid_by_listen_port(port) is None:
                logger.info("port {} released", port)
                return
            await asyncio.sleep(interval)
        logger.warning("port {} not released after {}s, proceeding anyway", port, timeout)

    async def start(self, spec: RestartSpec) -> None:
        cmd = spec.start_command
        logger.info("starting: {} (cwd={})", cmd, spec.working_dir)
        use_shell = os.name == "nt" or any(x in cmd for x in ("&&", "|", ";", ">", "<"))
        if use_shell:
            subprocess.Popen(
                cmd,
                cwd=spec.working_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=os.environ.copy(),
                shell=True,
            )
        else:
            args = shlex.split(cmd, posix=os.name != "nt")
            subprocess.Popen(
                args,
                cwd=spec.working_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=os.environ.copy(),
            )
        await asyncio.sleep(0.2)


def pid_cmdline_matches(pid: int, keywords: Iterable[str]) -> bool:
    try:
        p = psutil.Process(pid)
        cmd = " ".join(p.cmdline())
        return all(k in cmd for k in keywords)
    except psutil.NoSuchProcess:
        return False
    except Exception:
        return False


def find_pid_by_listen_port(port: int) -> Optional[int]:
    try:
        for c in psutil.net_connections(kind="inet"):
            if not c.laddr:
                continue
            if c.laddr.port != port:
                continue
            if c.status != psutil.CONN_LISTEN:
                continue
            return c.pid
    except Exception:
        return None
    return None
