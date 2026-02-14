from __future__ import annotations

import asyncio
import os
import signal
from typing import Any

import yaml
from loguru import logger

from src.core.engine import CloudWatchConfig, GuardianSettings, MonitorEngine, ServiceConfig
from src.core.scheduler import Scheduler
from src.utils.logger import setup_logger
from src.utils.notifier import Notifier, SqsConfig


def _load_yaml(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _load_configs(config_dir: str) -> tuple[GuardianSettings, Notifier, CloudWatchConfig, list[ServiceConfig]]:
    global_cfg = _load_yaml(os.path.join(config_dir, "global.yaml"))
    g = global_cfg.get("guardian", {})
    settings = GuardianSettings(
        grace_period_seconds=int(g.get("grace_period_seconds", 60)),
        http_timeout_seconds=int(g.get("http_timeout_seconds", 10)),
        cooldown_seconds=int(g.get("cooldown_seconds", 60)),
        check_interval_seconds=int(g.get("check_interval_seconds", 10)),
    )

    ncfg = global_cfg.get("notifier", {}).get("sqs", {})
    sqs = SqsConfig(
        enabled=bool(ncfg.get("enabled", False)),
        queue_url=str(ncfg.get("queue_url", "")),
        region=str(ncfg.get("region", "")),
    )
    notifier = Notifier(sqs=sqs)

    mcfg = global_cfg.get("metrics", {}).get("cloudwatch", {})
    cloudwatch = CloudWatchConfig(
        enabled=bool(mcfg.get("enabled", False)),
        namespace=str(mcfg.get("namespace", "MyClusterHealth")),
        metric_name=str(mcfg.get("metric_name", "ServerBadStatus")),
        region=str(mcfg.get("region", "")),
    )

    services: list[ServiceConfig] = []
    allowlist_env = (os.environ.get("AG_SERVICE_ALLOWLIST") or "").strip()
    if allowlist_env:
        allowlist = {x.strip() for x in allowlist_env.split(",") if x.strip()}
    else:
        allowlist = {"s3_watcher", "text_extraction"}
    for fn in os.listdir(config_dir):
        if not fn.endswith(".yaml") or fn == "global.yaml":
            continue
        cfg = _load_yaml(os.path.join(config_dir, fn))
        svc_name = str(cfg.get("service_name") or "").strip()
        if not svc_name:
            continue
        if svc_name and svc_name not in allowlist:
            continue
        t = cfg.get("thresholds", {})
        hc = cfg.get("health_check", {})
        pm = cfg.get("process_match", {})
        ac = cfg.get("actions", {})
        services.append(
            ServiceConfig(
                name=svc_name,
                health_url=str(hc.get("url")),
                health_method=str(hc.get("method", "GET")),
                health_timeout_seconds=float(hc.get("timeout", settings.http_timeout_seconds)),
                health_retry_count=int(hc.get("retry_count", 1)),
                process_port=(int(pm.get("port")) if pm.get("port", None) is not None else None),
                process_cmd_keyword=str(pm.get("cmd_keyword", "")),
                start_command=str(ac.get("start_command")),
                stop_signal=str(ac.get("stop_signal", "")),
                working_dir=str(ac.get("working_dir", ".")),
                thresholds=dict(t),
                disk_path=str(cfg.get("disk_path", "/")),
                log_path=str(cfg.get("log_path", "")),
            )
        )

    return settings, notifier, cloudwatch, services


async def main() -> None:
    config_dir = os.environ.get("AG_CONFIG_DIR") or os.path.join(os.path.dirname(__file__), "..", "config")
    settings, notifier, cloudwatch, services = _load_configs(os.path.abspath(config_dir))

    setup_logger(os.environ.get("AG_LOG_LEVEL", "INFO"))
    logger.info("Agent-Guardian starting, services={}", [s.name for s in services])

    engine = MonitorEngine(settings=settings, services=services, notifier=notifier, cloudwatch=cloudwatch)
    scheduler = Scheduler()
    scheduler.add_job(engine.tick, seconds=settings.check_interval_seconds)
    scheduler.start()

    loop = asyncio.get_running_loop()

    def _request_shutdown() -> None:
        logger.warning("shutdown requested")
        scheduler.shutdown()

    try:
        loop.add_signal_handler(signal.SIGTERM, _request_shutdown)
        loop.add_signal_handler(signal.SIGINT, _request_shutdown)
    except NotImplementedError:
        pass
    await scheduler.run_forever()


if __name__ == "__main__":
    asyncio.run(main())
