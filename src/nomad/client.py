"""
HashiCorp Nomad HTTP API client.

Provides:
  - job status inspection
  - allocation inspection
  - allocation log fetching
  - rolling restart
  - job rollback
  - deployment status
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

POLL_INTERVAL = 10


class NomadAllocationStatus:
    def __init__(self, alloc_id: str, task_states: dict, client_status: str):
        self.alloc_id = alloc_id
        self.task_states = task_states
        self.client_status = client_status

    @property
    def healthy(self) -> bool:
        return self.client_status == "running" and all(
            t.get("State") == "running" for t in self.task_states.values()
        )

    @property
    def failed(self) -> bool:
        return self.client_status in ("failed", "lost") or any(
            t.get("State") == "dead" for t in self.task_states.values()
        )


class NomadDeploymentResult:
    def __init__(self, status: str, healthy_allocs: int, unhealthy_allocs: int,
                 deployment_id: str = ""):
        self.status = status          # running | successful | failed | cancelled
        self.healthy_allocs = healthy_allocs
        self.unhealthy_allocs = unhealthy_allocs
        self.deployment_id = deployment_id

    @property
    def succeeded(self) -> bool:
        return self.status == "successful"

    @property
    def failed(self) -> bool:
        return self.status in ("failed", "cancelled")


class NomadClient:
    def __init__(self, address: str, token: str = "",
                 namespace: str = "default"):
        self._base = address.rstrip("/")
        self._headers = {"Content-Type": "application/json"}
        if token:
            self._headers["X-Nomad-Token"] = token
        self._ns = namespace

    def _params(self, extra: Optional[dict] = None) -> dict:
        p = {"namespace": self._ns}
        if extra:
            p.update(extra)
        return p

    # ------------------------------------------------------------------
    # Job operations
    # ------------------------------------------------------------------

    async def get_job(self, job_id: str) -> dict:
        url = f"{self._base}/v1/job/{job_id}"
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, headers=self._headers,
                                    params=self._params())
            resp.raise_for_status()
        return resp.json()

    async def get_job_versions(self, job_id: str) -> list[dict]:
        url = f"{self._base}/v1/job/{job_id}/versions"
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, headers=self._headers,
                                    params=self._params())
            resp.raise_for_status()
        return resp.json().get("Versions", [])

    async def submit_job(self, job_spec: dict) -> dict:
        url = f"{self._base}/v1/jobs"
        async with httpx.AsyncClient() as client:
            resp = await client.post(url, headers=self._headers,
                                     params=self._params(),
                                     json={"Job": job_spec})
            resp.raise_for_status()
        return resp.json()

    async def rollback_job(self, job_id: str, version: int) -> dict:
        url = f"{self._base}/v1/job/{job_id}/revert"
        body = {"JobID": job_id, "JobVersion": version}
        async with httpx.AsyncClient() as client:
            resp = await client.post(url, headers=self._headers,
                                     params=self._params(), json=body)
            resp.raise_for_status()
        return resp.json()

    # ------------------------------------------------------------------
    # Deployment tracking
    # ------------------------------------------------------------------

    async def get_latest_deployment(self, job_id: str) -> Optional[dict]:
        url = f"{self._base}/v1/job/{job_id}/deployments"
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, headers=self._headers,
                                    params=self._params({"per_page": "5"}))
            resp.raise_for_status()
        deployments = resp.json()
        return deployments[0] if deployments else None

    async def wait_for_deployment(self, job_id: str,
                                   timeout: int = 600) -> NomadDeploymentResult:
        """Poll until the latest deployment completes or times out."""
        elapsed = 0
        while elapsed < timeout:
            dep = await self.get_latest_deployment(job_id)
            if not dep:
                await asyncio.sleep(POLL_INTERVAL)
                elapsed += POLL_INTERVAL
                continue

            status = dep.get("Status", "")
            task_groups = dep.get("TaskGroups", {})
            healthy = sum(
                tg.get("HealthyAllocs", 0) for tg in task_groups.values()
            )
            unhealthy = sum(
                tg.get("UnhealthyAllocs", 0) for tg in task_groups.values()
            )

            if status in ("successful", "failed", "cancelled"):
                return NomadDeploymentResult(
                    status=status,
                    healthy_allocs=healthy,
                    unhealthy_allocs=unhealthy,
                    deployment_id=dep.get("ID", ""),
                )

            logger.debug(
                f"Deployment {dep.get('ID','')} status={status} "
                f"healthy={healthy} unhealthy={unhealthy}"
            )
            await asyncio.sleep(POLL_INTERVAL)
            elapsed += POLL_INTERVAL

        return NomadDeploymentResult(
            status="timed_out", healthy_allocs=0, unhealthy_allocs=0
        )

    # ------------------------------------------------------------------
    # Allocation operations
    # ------------------------------------------------------------------

    async def get_allocations(self, job_id: str) -> list[dict]:
        url = f"{self._base}/v1/job/{job_id}/allocations"
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, headers=self._headers,
                                    params=self._params())
            resp.raise_for_status()
        return resp.json()

    async def get_allocation_status(
        self, alloc_id: str
    ) -> NomadAllocationStatus:
        url = f"{self._base}/v1/allocation/{alloc_id}"
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, headers=self._headers)
            resp.raise_for_status()
        data = resp.json()
        return NomadAllocationStatus(
            alloc_id=alloc_id,
            task_states=data.get("TaskStates", {}),
            client_status=data.get("ClientStatus", ""),
        )

    async def get_allocation_logs(self, alloc_id: str, task: str,
                                   log_type: str = "stderr",
                                   tail_lines: int = 200) -> str:
        """Fetch recent logs for an allocation task."""
        url = f"{self._base}/v1/client/fs/logs/{alloc_id}"
        params = {
            "task": task,
            "type": log_type,
            "origin": "end",
            "offset": tail_lines * 200,  # rough byte estimate
            "plain": "true",
        }
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(url, headers=self._headers,
                                        params=params)
                if resp.status_code == 200:
                    return resp.text[-20_000:]
        except Exception as e:
            logger.warning(f"Could not fetch alloc logs {alloc_id}/{task}: {e}")
        return ""

    async def restart_allocation(self, alloc_id: str, task: str) -> bool:
        url = f"{self._base}/v1/client/allocation/{alloc_id}/restart"
        body = {"TaskName": task, "AllTasks": False}
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(url, headers=self._headers, json=body)
                return resp.status_code == 200
        except Exception as e:
            logger.warning(f"Could not restart alloc {alloc_id}: {e}")
            return False

    async def collect_failure_logs(self, job_id: str) -> str:
        """Collect logs from all failed/dead allocations for a job."""
        allocs = await self.get_allocations(job_id)
        log_parts = []
        for alloc in allocs:
            alloc_id = alloc.get("ID", "")
            client_status = alloc.get("ClientStatus", "")
            if client_status in ("failed", "lost", "complete"):
                task_states = alloc.get("TaskStates", {})
                for task_name, state in task_states.items():
                    if state.get("State") in ("dead",):
                        logs = await self.get_allocation_logs(
                            alloc_id, task_name, "stderr"
                        )
                        if logs:
                            log_parts.append(
                                f"=== Alloc {alloc_id[:8]} / Task {task_name} ===\n{logs}"
                            )
        return "\n\n".join(log_parts) if log_parts else "No failure logs found."
