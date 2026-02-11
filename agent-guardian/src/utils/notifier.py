from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from typing import Any, Optional

from loguru import logger

import boto3


@dataclass
class SqsConfig:
    enabled: bool
    queue_url: str
    region: str = ""


class Notifier:
    def __init__(self, sqs: Optional[SqsConfig]) -> None:
        self._sqs = sqs
        self._instance_id: str = os.environ.get("EC2_INSTANCE_ID", "") or os.environ.get("INSTANCE_ID", "")
        self._sqs_client = None
        if self._sqs and self._sqs.enabled and self._sqs.queue_url:
            region = (self._sqs.region or os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "").strip()
            self._sqs_client = boto3.client("sqs", region_name=region or None)

    @property
    def instance_id(self) -> str:
        return self._instance_id

    async def _ensure_instance_id(self) -> None:
        if self._instance_id:
            return
        self._instance_id = await asyncio.to_thread(_fetch_instance_id_best_effort)

    async def get_instance_id(self) -> str:
        await self._ensure_instance_id()
        return self._instance_id

    async def send_process_restart(self, service_name: str, reason: str) -> None:
        if not self._sqs or not self._sqs.enabled or not self._sqs.queue_url or not self._sqs_client:
            logger.warning("SQS notifier disabled: {} | {}", service_name, reason)
            return

        await self._ensure_instance_id()
        msg = {
            "instance_id": self._instance_id or "unknown",
            "service_name": service_name,
            "event": "PROCESS_RESTART",
            "reason": reason,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        }

        try:
            await asyncio.to_thread(
                self._sqs_client.send_message,
                QueueUrl=self._sqs.queue_url,
                MessageBody=json.dumps(msg, ensure_ascii=False),
            )
        except Exception as e:
            logger.exception("SQS send failed: {}", e)


def _fetch_instance_id_best_effort() -> str:
    iid = os.environ.get("EC2_INSTANCE_ID", "") or os.environ.get("INSTANCE_ID", "")
    if iid:
        return iid

    # Best-effort IMDSv2; if disabled, fall back to IMDSv1.
    try:
        import urllib.request

        token_req = urllib.request.Request(
            "http://169.254.169.254/latest/api/token",
            method="PUT",
            headers={"X-aws-ec2-metadata-token-ttl-seconds": "21600"},
        )
        with urllib.request.urlopen(token_req, timeout=0.4) as r:
            token = r.read().decode("utf-8")

        iid_req = urllib.request.Request(
            "http://169.254.169.254/latest/meta-data/instance-id",
            method="GET",
            headers={"X-aws-ec2-metadata-token": token},
        )
        with urllib.request.urlopen(iid_req, timeout=0.4) as r:
            return r.read().decode("utf-8")
    except Exception:
        pass

    try:
        import urllib.request

        iid_req = urllib.request.Request(
            "http://169.254.169.254/latest/meta-data/instance-id",
            method="GET",
        )
        with urllib.request.urlopen(iid_req, timeout=0.4) as r:
            return r.read().decode("utf-8")
    except Exception:
        return ""
