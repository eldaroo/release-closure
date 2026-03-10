"""
GitHub Actions / CI pipeline monitor.

Polls the GitHub API until a workflow run completes (or times out),
then returns logs and conclusion.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

POLL_INTERVAL = 15  # seconds between status polls
MAX_WAIT_SECONDS = 60 * 45  # 45 minutes max wait for CI


class CIResult:
    def __init__(self, run_id: int, conclusion: str, logs: str,
                 html_url: str = ""):
        self.run_id = run_id
        self.conclusion = conclusion   # success | failure | cancelled | timed_out
        self.logs = logs
        self.html_url = html_url

    @property
    def passed(self) -> bool:
        return self.conclusion == "success"


class GitHubMonitor:
    def __init__(self, token: str, owner: str, repo: str):
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        self.owner = owner
        self.repo = repo
        self._base = "https://api.github.com"

    # ------------------------------------------------------------------
    # Workflow runs
    # ------------------------------------------------------------------

    async def get_latest_run_for_sha(self, sha: str,
                                     workflow_name: Optional[str] = None
                                     ) -> Optional[dict]:
        """Find the most recent workflow run for a commit SHA."""
        url = f"{self._base}/repos/{self.owner}/{self.repo}/actions/runs"
        params = {"head_sha": sha, "per_page": 10}
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, headers=self._headers, params=params)
            resp.raise_for_status()
        runs = resp.json().get("workflow_runs", [])
        if workflow_name:
            runs = [r for r in runs if r["name"] == workflow_name]
        if not runs:
            return None
        return sorted(runs, key=lambda r: r["created_at"], reverse=True)[0]

    async def wait_for_run(self, run_id: int,
                           timeout: int = MAX_WAIT_SECONDS) -> CIResult:
        """
        Poll until the run finishes.
        Returns a CIResult with conclusion and logs.
        """
        url = f"{self._base}/repos/{self.owner}/{self.repo}/actions/runs/{run_id}"
        elapsed = 0
        async with httpx.AsyncClient(timeout=30) as client:
            while elapsed < timeout:
                resp = await client.get(url, headers=self._headers)
                resp.raise_for_status()
                run = resp.json()
                status = run.get("status")
                conclusion = run.get("conclusion")

                if status == "completed":
                    logs = await self._fetch_run_logs(run_id, client)
                    return CIResult(
                        run_id=run_id,
                        conclusion=conclusion or "unknown",
                        logs=logs,
                        html_url=run.get("html_url", ""),
                    )

                logger.debug(f"Run {run_id} status={status}, waiting...")
                await asyncio.sleep(POLL_INTERVAL)
                elapsed += POLL_INTERVAL

        # Timed out waiting
        return CIResult(run_id=run_id, conclusion="timed_out", logs="")

    async def _fetch_run_logs(self, run_id: int,
                               client: httpx.AsyncClient) -> str:
        """
        Download log archive for a run and return as text.
        GitHub returns a redirect to a zip; we get the URL and note it.
        For large logs we truncate to last 50k chars.
        """
        url = (f"{self._base}/repos/{self.owner}/{self.repo}"
               f"/actions/runs/{run_id}/logs")
        try:
            resp = await client.get(url, headers=self._headers,
                                    follow_redirects=True)
            if resp.status_code == 200:
                # Logs come as a zip; return raw text of binary (contains log lines)
                text = resp.content.decode("utf-8", errors="replace")
                # Trim to last 50k characters for context window efficiency
                return text[-50_000:] if len(text) > 50_000 else text
        except Exception as e:
            logger.warning(f"Could not fetch logs for run {run_id}: {e}")
        return ""

    async def trigger_workflow(self, workflow_id: str, ref: str,
                               inputs: Optional[dict] = None) -> int:
        """Trigger a workflow_dispatch and return the new run id."""
        url = (f"{self._base}/repos/{self.owner}/{self.repo}"
               f"/actions/workflows/{workflow_id}/dispatches")
        body = {"ref": ref, "inputs": inputs or {}}
        async with httpx.AsyncClient() as client:
            resp = await client.post(url, headers=self._headers, json=body)
            resp.raise_for_status()
        # Wait briefly, then find the new run
        await asyncio.sleep(5)
        run = await self.get_latest_run_for_sha(ref)
        return run["id"] if run else 0

    async def get_failed_jobs(self, run_id: int) -> list[dict]:
        """Return list of failed job details for a run."""
        url = (f"{self._base}/repos/{self.owner}/{self.repo}"
               f"/actions/runs/{run_id}/jobs")
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, headers=self._headers,
                                    params={"filter": "latest"})
            resp.raise_for_status()
        jobs = resp.json().get("jobs", [])
        return [j for j in jobs if j.get("conclusion") in ("failure", "cancelled")]

    async def get_job_logs(self, job_id: int) -> str:
        """Return raw log text for a single job."""
        url = (f"{self._base}/repos/{self.owner}/{self.repo}"
               f"/actions/jobs/{job_id}/logs")
        try:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                resp = await client.get(url, headers=self._headers)
                if resp.status_code == 200:
                    text = resp.text
                    return text[-30_000:] if len(text) > 30_000 else text
        except Exception as e:
            logger.warning(f"Could not fetch job {job_id} logs: {e}")
        return ""

    async def list_workflow_files(self) -> list[str]:
        """Return list of workflow file paths in .github/workflows/"""
        url = (f"{self._base}/repos/{self.owner}/{self.repo}"
               f"/contents/.github/workflows")
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, headers=self._headers)
            if resp.status_code == 404:
                return []
            resp.raise_for_status()
        return [f["name"] for f in resp.json()]
