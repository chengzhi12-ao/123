from __future__ import annotations

import asyncio
import time
import datetime
import os
from dataclasses import dataclass
from typing import Any, Optional

import boto3
import psutil
from loguru import logger

from src.core.process_ctrl import ProcessController, RestartSpec, find_pid_by_listen_port, pid_cmdline_matches
from src.core.scheduler import ServiceRuntime, ServiceStatus, run_limited
from src.monitors.disk import get_disk_stat
from src.monitors.log_watcher import LogWatcher
from src.monitors.network import dns_resolve, http_health_check, ping
from src.monitors.resource import get_gpu_stat, get_process_tree_usage, get_resource_stat
from src.utils.notifier import Notifier


@dataclass
class GuardianSettings:
    grace_period_seconds: int
    http_timeout_seconds: int
    cooldown_seconds: int
    check_interval_seconds: int


@dataclass
class CloudWatchConfig:
    enabled: bool
    namespace: str
    metric_name: str
    region: str = ""


@dataclass
class ServiceConfig:
    name: str
    health_url: str
    health_method: str
    health_timeout_seconds: float
    health_retry_count: int
    process_port: Optional[int]
    process_cmd_keyword: str
    start_command: str
    stop_signal: str
    working_dir: str
    thresholds: dict[str, Any]
    disk_path: str = "/"
    log_path: str = ""


class MonitorEngine:
    def __init__(
        self,
        settings: GuardianSettings,
        services: list[ServiceConfig],
        notifier: Notifier,
        cloudwatch: Optional[CloudWatchConfig] = None,
    ) -> None:
        self._settings = settings
        self._services = services
        self._notifier = notifier
        self._proc = ProcessController()
        self._started_at = time.time()
        self._cooldowns: dict[str, float] = {}
        self._cloudwatch = cloudwatch
        self._cw_client = None
        if self._cloudwatch and self._cloudwatch.enabled:
            region = self._cloudwatch.region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or ""
            region = (region or "").strip() or None
            self._cw_client = boto3.client("cloudwatch", region_name=region)
        self._last_metric_report_at: float = 0.0
        self._last_high_load_report_at: float = 0.0
        self._had_restart_since_report: bool = False
        self._had_severe_since_report: bool = False
        self._active_tasks: dict[str, Optional[int]] = {s.name: None for s in services}
        self._high_load: dict[str, bool] = {s.name: False for s in services}
        now = time.time()
        self._runtime: dict[str, ServiceRuntime] = {s.name: ServiceRuntime(status_changed_at=now) for s in services}
        self._log_watchers: dict[str, LogWatcher] = {
            s.name: LogWatcher(s.log_path) if s.log_path else LogWatcher("") for s in services
        }
        self._proc_tree_prev_cpu_times: dict[str, dict[int, float]] = {s.name: {} for s in services}
        self._proc_tree_prev_ts: dict[str, Optional[float]] = {s.name: None for s in services}
        self._proc_tree_last_log_at: dict[str, float] = {s.name: 0.0 for s in services}

    async def tick(self) -> None:
        await run_limited(self._services, self._check_service, concurrency=5)
        await self.report_to_cloudwatch()

    async def _check_service(self, svc: ServiceConfig) -> None:
        now = time.time()
        if now < self._cooldowns.get(svc.name, 0):
            return

        rt = self._runtime.setdefault(svc.name, ServiceRuntime(status_changed_at=time.time()))

        pid = self._resolve_pid(svc)
        if pid is None:
            rt.consecutive_failures += 1
            rt.set_status(ServiceStatus.UNHEALTHY)
            await self._handle_unhealthy(svc, "process_missing", {"pid": None})
            return

        self._maybe_log_process_tree(svc, pid, now)

        res = get_resource_stat()
        if res.cpu_percent >= float(svc.thresholds.get("cpu_percent", 95)):
            rt.consecutive_failures += 1
            rt.set_status(ServiceStatus.UNHEALTHY)
            await self._handle_unhealthy(svc, "cpu_high", {"cpu_percent": res.cpu_percent, "pid": pid})
            return
        if res.memory_percent >= float(svc.thresholds.get("memory_percent", 90)):
            rt.consecutive_failures += 1
            rt.set_status(ServiceStatus.UNHEALTHY)
            await self._handle_unhealthy(svc, "memory_high", {"memory_percent": res.memory_percent, "pid": pid})
            return

        disk = get_disk_stat(svc.disk_path)
        used_percent = 100.0 - float(disk.free_percent)
        if used_percent >= 90.0:
            self._had_severe_since_report = True
            logger.warning("disk usage high: {} used_percent={} path={}", svc.name, used_percent, svc.disk_path)
        if disk.free_percent < float(svc.thresholds.get("disk_free_percent_min", 5)):
            rt.consecutive_failures += 1
            rt.set_status(ServiceStatus.UNHEALTHY)
            await self._handle_unhealthy(
                svc,
                "disk_low",
                {"free_percent": disk.free_percent, "path": svc.disk_path, "pid": pid},
            )
            return

        log_burst = self._log_watchers[svc.name].poll()
        if log_burst and log_burst.count > int(svc.thresholds.get("error_burst_5m", 50)):
            rt.consecutive_failures += 1
            rt.set_status(ServiceStatus.UNHEALTHY)
            await self._handle_unhealthy(
                svc,
                "log_error_burst",
                {"count": log_burst.count, "window_seconds": log_burst.window_seconds, "pid": pid},
            )
            return

        gpu = get_gpu_stat()
        if (not gpu.ok) and gpu.error and ("Unable to determine the device handle" in gpu.error):
            self._had_severe_since_report = True
            logger.error("gpu driver unhealthy: {} err={}", svc.name, gpu.error)
        if gpu.ok and gpu.memory_percent is not None:
            if gpu.memory_percent >= float(svc.thresholds.get("gpu_memory_percent", 95)):
                rt.consecutive_failures += 1
                rt.set_status(ServiceStatus.UNHEALTHY)
                await self._handle_unhealthy(
                    svc,
                    "gpu_memory_high",
                    {"gpu_memory_percent": gpu.memory_percent, "used_mb": gpu.memory_used_mb, "total_mb": gpu.memory_total_mb, "pid": pid},
                )
                return

        if now - self._started_at < self._settings.grace_period_seconds:
            rt.set_status(ServiceStatus.STARTING)
            return

        if not dns_resolve("localhost"):
            rt.consecutive_failures += 1
            rt.set_status(ServiceStatus.UNHEALTHY)
            await self._handle_unhealthy(svc, "dns_failed", {"pid": pid})
            return

        check: Optional[Any] = None
        retries = max(1, int(svc.health_retry_count or 1))
        for _ in range(retries):
            check = await http_health_check(
                svc.health_url,
                timeout_seconds=float(svc.health_timeout_seconds or self._settings.http_timeout_seconds),
                method=svc.health_method,
            )
            if check.ok:
                break
        if not check.ok:
            fail_body_tasks = self._extract_active_tasks(check.body)
            last_known = self._active_tasks.get(svc.name)
            busy_tasks = fail_body_tasks if fail_body_tasks is not None else last_known
            tolerance = self._busy_tolerance(svc, busy_tasks)

            rt.consecutive_failures += 1
            rt.set_status(ServiceStatus.UNHEALTHY)

            if busy_tasks and busy_tasks > 0 and rt.consecutive_failures < tolerance:
                logger.warning(
                    "health_api_failed but tolerating: {} active_tasks={} consecutive_failures={}/{} pid={}",
                    svc.name, busy_tasks, rt.consecutive_failures, tolerance, pid,
                )
                return

            await self._handle_unhealthy(
                svc,
                "health_api_failed",
                {"url": svc.health_url, "status_code": check.status_code, "error": check.error,
                 "latency_ms": check.latency_ms, "pid": pid, "active_tasks": busy_tasks,
                 "tolerance": tolerance},
            )
            return

        active_tasks = self._extract_active_tasks(check.body)
        self._active_tasks[svc.name] = active_tasks
        active_tasks_max = int(svc.thresholds.get("active_tasks_max", 0) or 0)
        if active_tasks_max > 0 and (active_tasks is not None) and active_tasks >= active_tasks_max:
            self._high_load[svc.name] = True
            logger.warning(
                "high load: {} active_tasks={} active_tasks_max={} pid={}",
                svc.name,
                active_tasks,
                active_tasks_max,
                pid,
            )
        else:
            self._high_load[svc.name] = False

        if rt.status in (ServiceStatus.UNHEALTHY, ServiceStatus.RECOVERING):
            rt.set_status(ServiceStatus.RECOVERING)
        else:
            rt.set_status(ServiceStatus.RUNNING)
        rt.consecutive_failures = 0

    def _maybe_log_process_tree(self, svc: ServiceConfig, pid: int, now: float) -> None:
        enabled_env = (os.environ.get("AG_PROC_TREE_MONITOR") or "1").strip().lower()
        if enabled_env not in ("1", "true", "yes", "on"):
            return

        interval_s = float(os.environ.get("AG_PROC_TREE_LOG_INTERVAL_SECONDS", "60") or 60)
        if (now - float(self._proc_tree_last_log_at.get(svc.name, 0.0))) < interval_s:
            return

        prev_times = self._proc_tree_prev_cpu_times.get(svc.name) or {}
        prev_ts = self._proc_tree_prev_ts.get(svc.name)
        try:
            usages, cur_times, cur_ts = get_process_tree_usage(pid, prev_cpu_times=prev_times, prev_ts=prev_ts)
        except Exception:
            return

        self._proc_tree_prev_cpu_times[svc.name] = cur_times
        self._proc_tree_prev_ts[svc.name] = cur_ts
        self._proc_tree_last_log_at[svc.name] = now

        top = usages[:8]
        summary = [
            {
                "pid": u.pid,
                "ppid": u.ppid,
                "name": u.name,
                "cpu_percent": (round(u.cpu_percent, 2) if isinstance(u.cpu_percent, (int, float)) else None),
                "rss_mb": (round(u.rss_mb, 1) if isinstance(u.rss_mb, (int, float)) else None),
                "gpu_mem_mb": u.gpu_mem_mb,
            }
            for u in top
        ]
        logger.info("proc_tree_usage: {} root_pid={} items={} top={}", svc.name, pid, len(usages), summary)

    def _resolve_pid(self, svc: ServiceConfig) -> Optional[int]:
        if svc.process_port is not None:
            pid = find_pid_by_listen_port(int(svc.process_port))
            if pid is None:
                return None
            if self._is_zombie(pid):
                logger.warning("zombie process detected: {} pid={}", svc.name, pid)
                return None
            if svc.process_cmd_keyword and not pid_cmdline_matches(pid, [svc.process_cmd_keyword]):
                return None
            return pid

        for p in psutil.process_iter(attrs=["pid", "cmdline", "status"]):
            try:
                if p.info.get("status") == psutil.STATUS_ZOMBIE:
                    continue
                cmd = " ".join(p.info.get("cmdline") or [])
                if svc.process_cmd_keyword and svc.process_cmd_keyword in cmd:
                    return int(p.info["pid"])
            except Exception:
                continue
        return None

    @staticmethod
    def _is_zombie(pid: int) -> bool:
        try:
            return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
        except Exception:
            return False

    @staticmethod
    def _busy_tolerance(svc: ServiceConfig, active_tasks: Optional[int]) -> int:
        if active_tasks is None or active_tasks <= 0:
            return 1
        per_task = float(svc.thresholds.get("busy_tolerance_per_task", 0.5))
        cap = int(svc.thresholds.get("busy_tolerance_max", 6))
        return min(1 + int(active_tasks * per_task), max(cap, 1))

    async def _handle_unhealthy(self, svc: ServiceConfig, reason: str, details: dict[str, Any]) -> None:
        logger.error("{} unhealthy: {} {}", svc.name, reason, details)
        self._had_restart_since_report = True
        notify_reason = reason.upper()
        if reason == "gpu_memory_high":
            notify_reason = "GPU_MEM_EXCEEDED"
        elif reason == "health_api_failed":
            sc = details.get("status_code")
            err = str(details.get("error", ""))
            if sc == 500:
                notify_reason = "HTTP_500"
            elif sc == 404:
                notify_reason = "HTTP_404"
            elif err.startswith("timeout"):
                notify_reason = "HTTP_TIMEOUT"
            else:
                notify_reason = "HTTP_ERROR"
        task = asyncio.create_task(self._notifier.send_process_restart(service_name=svc.name, reason=notify_reason))
        task.add_done_callback(lambda t: t.exception() and logger.debug("sqs notify task failed: {}", t.exception()))

        pid = details.get("pid")
        await self._proc.restart(
            svc.name,
            pid if isinstance(pid, int) else None,
            RestartSpec(start_command=svc.start_command, working_dir=svc.working_dir, log_path=svc.log_path, port=svc.process_port),
        )
        self._cooldowns[svc.name] = time.time() + self._settings.cooldown_seconds

    async def report_to_cloudwatch(self) -> None:
        if not self._cloudwatch or not self._cloudwatch.enabled or not self._cw_client:
            return

        now = time.time()
        any_high_load = any(bool(v) for v in self._high_load.values())
        should_report_health = (not self._last_metric_report_at) or ((now - self._last_metric_report_at) >= 60.0)
        should_report_load = any_high_load and ((not self._last_high_load_report_at) or ((now - self._last_high_load_report_at) >= 10.0))
        if not should_report_health and not should_report_load:
            return

        health_score = 1.0 if (self._had_restart_since_report or self._had_severe_since_report) else 0.0

        instance_id = await self._notifier.get_instance_id()
        iid = instance_id or "unknown"

        metric_data: list[dict[str, Any]] = []
        ts = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc)
        if should_report_health:
            metric_data.append(
                {
                    "MetricName": self._cloudwatch.metric_name,
                    "Dimensions": [{"Name": "InstanceId", "Value": iid}],
                    "Timestamp": ts,
                    "Value": float(health_score),
                    "Unit": "Count",
                }
            )
            for svc in self._services:
                at = self._active_tasks.get(svc.name)
                dims = [{"Name": "InstanceId", "Value": iid}, {"Name": "ServiceName", "Value": svc.name}]
                if at is not None:
                    metric_data.append({"MetricName": "ActiveTasks", "Dimensions": dims, "Timestamp": ts, "Value": float(at), "Unit": "Count"})
            self._last_metric_report_at = now
            self._had_restart_since_report = False
            self._had_severe_since_report = False
        if should_report_load:
            for svc in self._services:
                hl = 1.0 if self._high_load.get(svc.name, False) else 0.0
                dims = [{"Name": "InstanceId", "Value": iid}, {"Name": "ServiceName", "Value": svc.name}]
                metric_data.append({"MetricName": "HighLoad", "Dimensions": dims, "Timestamp": ts, "Value": float(hl), "Unit": "Count"})
            self._last_high_load_report_at = now

        try:
            await asyncio.to_thread(
                self._cw_client.put_metric_data,
                Namespace=self._cloudwatch.namespace,
                MetricData=metric_data,
            )
        except Exception as e:
            logger.exception("cloudwatch PutMetricData failed: {}", e)

    @staticmethod
    def _extract_active_tasks(body: Optional[dict[str, Any]]) -> Optional[int]:
        if not body:
            return None
        candidates: list[Any] = [
            body.get("active_tasks"),
            body.get("activeTasks"),
            body.get("in_flight"),
            body.get("inflight"),
            body.get("concurrency"),
            body.get("concurrent_requests"),
            body.get("requests_in_flight"),
            body.get("running_tasks"),
        ]
        metrics = body.get("metrics")
        if isinstance(metrics, dict):
            candidates.extend([
                metrics.get("active_tasks"),
                metrics.get("activeTasks"),
                metrics.get("in_flight"),
                metrics.get("concurrency"),
            ])

        for v in candidates:
            if v is None:
                continue
            try:
                if isinstance(v, bool):
                    continue
                n = int(float(v))
                if n < 0:
                    return None
                return n
            except Exception:
                continue
        return None
