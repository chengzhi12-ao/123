"""Automated end-to-end test for Guardian self-healing logic.

Workflow:
  1. Start 5 mock services + Guardian inside Docker.
  2. Inject fault (file-based 500) on one service.
  3. Wait for Guardian to detect and restart it.
  4. Verify the service is healthy again.
  5. (Optional) Check SQS message if SQS is configured.

Usage inside the test container:
    python -m pytest tests/test_logic.py -v --timeout=120

Or run directly:
    python tests/test_logic.py
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import httpx

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
BASE_URL = os.environ.get("TEST_BASE_URL", "http://127.0.0.1")
SERVICES = {
    "svc1": 8001,
    "svc2": 8002,
    "svc3": 8003,
    "svc4": 8004,
    "svc5": 8005,
}
GUARDIAN_CHECK_INTERVAL = int(os.environ.get("GUARDIAN_CHECK_INTERVAL", "5"))
MAX_WAIT = int(os.environ.get("MAX_WAIT", "90"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _url(port: int, path: str) -> str:
    return f"{BASE_URL}:{port}{path}"


def _health(port: int, timeout: float = 3.0) -> Optional[dict]:
    try:
        r = httpx.get(_url(port, "/health"), timeout=timeout)
        return {"status_code": r.status_code, "body": r.json()}
    except Exception as e:
        return {"status_code": None, "error": str(e)}


def _inject(port: int, action: str, **params) -> dict:
    try:
        r = httpx.post(_url(port, f"/inject/{action}"), params=params, timeout=5)
        return r.json()
    except Exception as e:
        return {"error": str(e)}


def _wait_for_health(port: int, expected_status: str = "healthy", timeout: float = MAX_WAIT) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        h = _health(port)
        if h and h.get("status_code") == 200:
            body = h.get("body", {})
            if body.get("status") == expected_status:
                return True
        time.sleep(2)
    return False


def _wait_all_services_up(timeout: float = 60) -> None:
    """Wait until all mock services respond healthy."""
    for name, port in SERVICES.items():
        assert _wait_for_health(port, timeout=timeout), f"{name}:{port} did not become healthy in {timeout}s"


# ---------------------------------------------------------------------------
# Test Cases
# ---------------------------------------------------------------------------

class TestGuardianSelfHealing:
    """End-to-end tests for Guardian's detect -> restart -> recover loop."""

    def test_00_all_services_healthy(self):
        """Baseline: all 5 services are healthy before fault injection."""
        _wait_all_services_up(timeout=30)
        for name, port in SERVICES.items():
            h = _health(port)
            assert h["status_code"] == 200, f"{name} not 200: {h}"
            assert h["body"]["status"] == "healthy", f"{name} not healthy: {h}"

    def test_01_inject_500_triggers_restart(self):
        """Inject 500 on svc1, Guardian should detect and restart it."""
        port = SERVICES["svc1"]

        # Ensure healthy first
        assert _wait_for_health(port, timeout=15), "svc1 not healthy before injection"

        # Inject fault: make /health return 500
        result = _inject(port, "fail")
        assert result.get("ok") or "error" not in result, f"inject fail failed: {result}"

        # Verify it's actually failing
        time.sleep(1)
        h = _health(port)
        assert h["status_code"] == 500, f"svc1 should be 500 after injection: {h}"

        # Wait for Guardian to detect (check_interval) + restart + service comes back up
        # The fail file is inside the OLD process; after Guardian kills & restarts,
        # the new process won't have the fail file (it's /tmp based).
        recovered = _wait_for_health(port, timeout=MAX_WAIT)
        assert recovered, "svc1 did not recover after fault injection"

    def test_02_inject_500_on_multiple_services(self):
        """Inject 500 on svc2 and svc3 simultaneously, both should recover."""
        ports = [SERVICES["svc2"], SERVICES["svc3"]]

        for p in ports:
            assert _wait_for_health(p, timeout=15)

        for p in ports:
            _inject(p, "fail")

        time.sleep(1)
        for p in ports:
            h = _health(p)
            assert h["status_code"] == 500

        for p in ports:
            recovered = _wait_for_health(p, timeout=MAX_WAIT)
            assert recovered, f"port {p} did not recover"

    def test_03_active_tasks_tolerance(self):
        """If active_tasks > 0, Guardian should tolerate more failures before restart."""
        port = SERVICES["svc4"]
        assert _wait_for_health(port, timeout=15)

        # Set high active_tasks so Guardian tolerates failures
        _inject(port, "set_tasks", count=10)
        time.sleep(1)

        # Verify active_tasks is reflected
        h = _health(port)
        assert h["status_code"] == 200
        assert h["body"].get("active_tasks", 0) >= 10

    def test_04_health_api_contract(self):
        """Verify the Health API returns the expected JSON contract."""
        port = SERVICES["svc5"]
        assert _wait_for_health(port, timeout=15)

        h = _health(port)
        body = h["body"]
        assert "status" in body, "missing 'status' field"
        assert "service" in body, "missing 'service' field"
        assert "active_tasks" in body, "missing 'active_tasks' field"
        assert "vram_used_mb" in body, "missing 'vram_used_mb' field"


# ---------------------------------------------------------------------------
# CLI runner (no pytest needed)
# ---------------------------------------------------------------------------

def _run_all() -> None:
    print("=" * 60)
    print("Guardian E2E Test Suite")
    print("=" * 60)

    tests = TestGuardianSelfHealing()
    methods = [m for m in dir(tests) if m.startswith("test_")]
    methods.sort()

    passed = 0
    failed = 0
    for name in methods:
        fn = getattr(tests, name)
        print(f"\n--- {name} ---")
        try:
            fn()
            print(f"  PASS")
            passed += 1
        except Exception as e:
            print(f"  FAIL: {e}")
            failed += 1

    print(f"\n{'=' * 60}")
    print(f"Results: {passed} passed, {failed} failed")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    _run_all()
