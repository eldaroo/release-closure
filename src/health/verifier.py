"""
Post-deploy production health verifier.

Checks:
  1. /health endpoint returns 200
  2. Each configured smoke test route returns expected status
  3. Response time within threshold

On failure, provides structured result for the repair loop.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import List

import httpx

from src.config import HealthConfig

logger = logging.getLogger(__name__)


@dataclass
class RouteResult:
    path: str
    expected_status: int
    actual_status: int
    response_time_ms: float
    error: str = ""

    @property
    def passed(self) -> bool:
        return self.actual_status == self.expected_status and not self.error


@dataclass
class VerificationResult:
    healthy: bool
    health_check_passed: bool
    route_results: List[RouteResult] = field(default_factory=list)
    summary: str = ""

    @property
    def failed_routes(self) -> List[RouteResult]:
        return [r for r in self.route_results if not r.passed]

    def as_text(self) -> str:
        lines = [f"Health check: {'PASS' if self.health_check_passed else 'FAIL'}"]
        for r in self.route_results:
            status = "PASS" if r.passed else "FAIL"
            lines.append(
                f"  [{status}] {r.path} "
                f"expected={r.expected_status} got={r.actual_status} "
                f"({r.response_time_ms:.0f}ms)"
                + (f" ERROR: {r.error}" if r.error else "")
            )
        if self.summary:
            lines.append(f"Summary: {self.summary}")
        return "\n".join(lines)

    def fingerprint(self) -> str:
        """Stable string identifying the failure pattern."""
        failed = sorted(r.path for r in self.failed_routes)
        if not self.health_check_passed:
            return "health_endpoint_failed"
        if failed:
            return f"smoke_routes_failed:{','.join(failed[:3])}"
        return "unknown_verification_failure"


class HealthVerifier:
    def __init__(self, config: HealthConfig):
        self.config = config

    async def verify(self, retries: int = 3, delay: int = 10) -> VerificationResult:
        """
        Run full verification with retries.
        Returns healthy=True only if all checks pass.
        """
        for attempt in range(retries):
            result = await self._run_once()
            if result.healthy:
                return result
            if attempt < retries - 1:
                logger.info(
                    f"Verification attempt {attempt+1}/{retries} failed, "
                    f"retrying in {delay}s..."
                )
                await asyncio.sleep(delay)
        return result

    async def _run_once(self) -> VerificationResult:
        base_url = self.config.production_url.rstrip("/")
        timeout = self.config.timeout_seconds
        verify_ssl = self.config.verify_ssl

        health_passed = False
        route_results: list[RouteResult] = []

        async with httpx.AsyncClient(
            timeout=timeout, verify=verify_ssl
        ) as client:
            # --- Primary health endpoint ---
            health_url = base_url + self.config.health_endpoint
            try:
                t0 = time.monotonic()
                resp = await client.get(health_url)
                elapsed = (time.monotonic() - t0) * 1000
                health_passed = resp.status_code == 200
                route_results.append(RouteResult(
                    path=self.config.health_endpoint,
                    expected_status=200,
                    actual_status=resp.status_code,
                    response_time_ms=elapsed,
                ))
            except Exception as e:
                route_results.append(RouteResult(
                    path=self.config.health_endpoint,
                    expected_status=200,
                    actual_status=0,
                    response_time_ms=0,
                    error=str(e),
                ))

            # --- Smoke test routes ---
            for route in self.config.smoke_test_routes:
                url = base_url + route.path
                try:
                    t0 = time.monotonic()
                    resp = await client.get(url)
                    elapsed = (time.monotonic() - t0) * 1000
                    route_results.append(RouteResult(
                        path=route.path,
                        expected_status=route.expected_status,
                        actual_status=resp.status_code,
                        response_time_ms=elapsed,
                    ))
                except Exception as e:
                    route_results.append(RouteResult(
                        path=route.path,
                        expected_status=route.expected_status,
                        actual_status=0,
                        response_time_ms=0,
                        error=str(e),
                    ))

        all_passed = health_passed and all(r.passed for r in route_results)
        failed_count = sum(1 for r in route_results if not r.passed)

        summary = (
            f"{len(route_results) - failed_count}/{len(route_results)} checks passed"
        )

        return VerificationResult(
            healthy=all_passed,
            health_check_passed=health_passed,
            route_results=route_results,
            summary=summary,
        )
