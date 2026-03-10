"""
Persistent Worker Loop — drives the state machine for each event.

The worker:
  1. Pulls events from the queue
  2. Parses the event into an EventContext
  3. Drives the StateMachine through all stages
  4. Uses monitor, repair, nomad, verifier, and escalation components
  5. Persists state after every transition

One worker task runs per concurrent event (max_concurrent configurable).
"""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Optional

import git

from src.claude_integration.analyzer import ClaudeAnalyzer
from src.config import Settings
from src.escalation.manager import EscalationManager
from src.health.verifier import HealthVerifier
from src.monitor.github_monitor import GitHubMonitor
from src.nomad.client import NomadClient
from src.queue.event_queue import EventQueue, RawEvent
from src.repair.engine import RepairEngine
from src.state.machine import EventContext, State, StateMachine
from src.state.persistence import StateStore

logger = logging.getLogger(__name__)

MAX_CONCURRENT = 3  # max simultaneous event lifecycles


class Worker:
    def __init__(self, settings: Settings, queue: EventQueue,
                 store: StateStore):
        self.settings = settings
        self.queue = queue
        self.store = store
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT)

        # Initialize components
        self._gh_monitor = GitHubMonitor(
            token=settings.github.token,
            owner=settings.github.owner,
            repo=settings.github.repo,
        )
        self._nomad = NomadClient(
            address=settings.nomad.address,
            token=settings.nomad.token,
            namespace=settings.nomad.namespace,
        )
        self._analyzer = ClaudeAnalyzer(
            api_key=settings.claude.api_key,
            model=settings.claude.model,
            max_tokens=settings.claude.max_tokens,
            temperature=settings.claude.temperature,
        )
        self._health = HealthVerifier(settings.health)
        self._escalation = EscalationManager(settings.escalation)
        self._repo_path: Optional[str] = None

    async def run(self):
        """Main event loop — runs forever."""
        await self._prepare_local_repo()
        logger.info("Worker started. Waiting for events...")

        while True:
            raw_event = await self.queue.get()
            asyncio.create_task(self._handle_event_safe(raw_event))

    async def _handle_event_safe(self, raw: RawEvent):
        async with self._semaphore:
            try:
                await self._handle_event(raw)
            except Exception as e:
                logger.exception(f"Unhandled error processing event {raw.delivery_id}: {e}")
            finally:
                await self.queue.ack(raw.delivery_id)

    # ------------------------------------------------------------------
    # Event dispatch
    # ------------------------------------------------------------------

    async def _handle_event(self, raw: RawEvent):
        ctx = self._parse_event(raw)
        if ctx is None:
            logger.warning(f"Could not parse event {raw.delivery_id}")
            return

        sm = StateMachine(
            ctx=ctx,
            max_retries=self.settings.retry.max_retries_per_stage,
            max_identical_fingerprints=self.settings.retry.max_identical_fingerprints,
            time_budget_minutes=self.settings.retry.total_time_budget_minutes,
        )

        await self.store.upsert(ctx, sm.state)
        logger.info(f"Processing event {ctx.event_id} | {ctx.event_type} | {ctx.branch} | {ctx.sha[:8]}")

        await self._drive_state_machine(ctx, sm)

    def _parse_event(self, raw: RawEvent) -> Optional[EventContext]:
        p = raw.payload
        event_id = raw.delivery_id
        settings = self.settings

        if raw.event_type == "push":
            return EventContext(
                event_id=event_id,
                event_type="push",
                sha=p.get("after", ""),
                branch=p.get("ref", "").replace("refs/heads/", ""),
            )

        if raw.event_type == "pull_request":
            pr = p.get("pull_request", {})
            head = pr.get("head", {})
            return EventContext(
                event_id=event_id,
                event_type="pull_request",
                sha=head.get("sha", ""),
                branch=head.get("ref", ""),
                pr_number=pr.get("number"),
            )

        if raw.event_type == "workflow_run":
            run = p.get("workflow_run", {})
            return EventContext(
                event_id=event_id,
                event_type="workflow_run",
                sha=run.get("head_sha", ""),
                branch=run.get("head_branch", ""),
                workflow_run_id=run.get("id"),
            )

        if raw.event_type in ("check_run", "check_suite"):
            obj = p.get("check_run") or p.get("check_suite") or {}
            commit = obj.get("head_sha", "") or obj.get("before", "")
            branch = obj.get("head_branch", settings.github.main_branch)
            return EventContext(
                event_id=event_id,
                event_type=raw.event_type,
                sha=commit,
                branch=branch,
            )

        return None

    # ------------------------------------------------------------------
    # State machine driver
    # ------------------------------------------------------------------

    async def _drive_state_machine(self, ctx: EventContext, sm: StateMachine):
        """
        Drive the event through all states until terminal.
        Each state handler performs I/O and calls the appropriate transition.
        """
        while not sm.is_terminal():
            logger.info(f"[{ctx.event_id[:8]}] State: {sm.state.value}")
            await self.store.upsert(ctx, sm.state)

            if sm.state == State.EVENT_RECEIVED:
                await self._handle_event_received(ctx, sm)

            elif sm.state == State.CI_RUNNING:
                await self._handle_ci_running(ctx, sm)

            elif sm.state == State.CI_FAILED:
                await self._handle_ci_failed(ctx, sm)

            elif sm.state == State.FIXING_CI:
                await self._handle_fixing_ci(ctx, sm)

            elif sm.state == State.DEPLOY_RUNNING:
                await self._handle_deploy_running(ctx, sm)

            elif sm.state == State.DEPLOY_FAILED:
                await self._handle_deploy_failed(ctx, sm)

            elif sm.state == State.NOMAD_ALLOCATION_FAILURE:
                await self._handle_nomad_alloc_failure(ctx, sm)

            elif sm.state == State.POST_DEPLOY_VERIFICATION:
                await self._handle_post_deploy_verification(ctx, sm)

            elif sm.state == State.RECOVERY_LOOP:
                await self._handle_recovery_loop(ctx, sm)

            else:
                logger.error(f"Unhandled state: {sm.state}")
                sm.force_escalate(f"Unhandled state: {sm.state}")

        # Terminal state reached
        await self.store.upsert(ctx, sm.state)
        if sm.state == State.SUCCESS:
            logger.info(f"[{ctx.event_id[:8]}] SUCCESS: {ctx.branch}/{ctx.sha[:8]}")
        elif sm.state == State.ESCALATE:
            reason = sm.history()[-1][1]
            logger.warning(f"[{ctx.event_id[:8]}] ESCALATED: {reason}")
            await self._escalation.escalate(ctx, sm, reason)

    # ------------------------------------------------------------------
    # State handlers
    # ------------------------------------------------------------------

    async def _handle_event_received(self, ctx: EventContext, sm: StateMachine):
        """Wait briefly to allow CI to be triggered, then start monitoring."""
        await asyncio.sleep(10)  # GitHub Actions takes a few seconds to start

        run = await self._gh_monitor.get_latest_run_for_sha(ctx.sha)
        if run:
            ctx.workflow_run_id = run["id"]
            sm.on_ci_started()
        else:
            # No run found yet — treat as CI started (will poll below)
            sm.on_ci_started()

    async def _handle_ci_running(self, ctx: EventContext, sm: StateMachine):
        """Poll until CI completes."""
        run_id = ctx.workflow_run_id
        if not run_id:
            # Try to find it
            run = await self._gh_monitor.get_latest_run_for_sha(ctx.sha)
            if run:
                run_id = run["id"]
                ctx.workflow_run_id = run_id
            else:
                await asyncio.sleep(30)
                return  # stay in CI_RUNNING

        result = await self._gh_monitor.wait_for_run(run_id)
        ctx.ci_logs = result.logs

        if result.passed:
            sm.on_ci_passed()
        else:
            # Collect richer logs from failed jobs
            failed_jobs = await self._gh_monitor.get_failed_jobs(run_id)
            job_logs = []
            for job in failed_jobs[:3]:  # top 3 failed jobs
                logs = await self._gh_monitor.get_job_logs(job["id"])
                job_logs.append(f"=== Job: {job['name']} ===\n{logs}")
            ctx.ci_logs = "\n\n".join(job_logs) or result.logs

            fingerprint = self._fingerprint_from_logs(ctx.ci_logs)
            sm.on_ci_failed(fingerprint)

    async def _handle_ci_failed(self, ctx: EventContext, sm: StateMachine):
        """Invoke Claude to analyze and prepare a fix."""
        repair = RepairEngine(
            settings=self.settings,
            analyzer=self._analyzer,
            repo_local_path=self._repo_path,
        )

        attempt = ctx.get_retry("ci")
        result = await repair.repair_ci_failure(
            ci_logs=ctx.ci_logs,
            sha=ctx.sha,
            attempt=attempt,
        )

        if result.analysis:
            ctx.fix_attempts.append({
                "attempt": attempt,
                "stage": "ci",
                "fingerprint": result.analysis.fingerprint,
                "fix": result.analysis.suggested_fix,
            })
            ctx.error_summary = result.analysis.root_cause

        if result.success:
            sm.on_fix_ready()
            # Wait for new CI run to be triggered by the push
            await asyncio.sleep(15)
            new_run = await self._gh_monitor.get_latest_run_for_sha(result.commit_sha)
            if new_run:
                ctx.workflow_run_id = new_run["id"]
                ctx.sha = result.commit_sha
            sm.on_fix_pushed()
        else:
            sm.force_escalate(f"Repair engine failed: {result.error}")

    async def _handle_fixing_ci(self, ctx: EventContext, sm: StateMachine):
        """Fix was committed — transition handled in _handle_ci_failed."""
        # This state is a pass-through (commit + push already happened)
        sm.on_fix_pushed()

    async def _handle_deploy_running(self, ctx: EventContext, sm: StateMachine):
        """Wait for Nomad deployment to complete."""
        result = await self._nomad.wait_for_deployment(
            self.settings.nomad.job_id,
            timeout=300,
        )

        if result.succeeded:
            sm.on_deploy_success()
        elif result.failed:
            fp = f"nomad_deploy_failed:{result.status}"
            sm.on_deploy_failed(fp)
        else:
            # timed_out
            sm.on_deploy_failed("nomad_deploy_timed_out")

    async def _handle_deploy_failed(self, ctx: EventContext, sm: StateMachine):
        """Collect Nomad logs, analyze, apply fix."""
        nomad_logs = await self._nomad.collect_failure_logs(
            self.settings.nomad.job_id
        )
        ctx.nomad_logs = nomad_logs

        # Attempt rollback first to restore production
        await self._attempt_rollback()

        fingerprint = self._fingerprint_from_logs(nomad_logs)
        sm.on_nomad_allocation_failed(fingerprint)

    async def _handle_nomad_alloc_failure(
        self, ctx: EventContext, sm: StateMachine
    ):
        """Invoke Claude to fix Nomad-level failure."""
        repair = RepairEngine(
            settings=self.settings,
            analyzer=self._analyzer,
            repo_local_path=self._repo_path,
        )
        attempt = ctx.get_retry("nomad")
        result = await repair.repair_nomad_failure(
            nomad_logs=ctx.nomad_logs,
            sha=ctx.sha,
            attempt=attempt,
        )

        if result.analysis:
            ctx.fix_attempts.append({
                "attempt": attempt,
                "stage": "nomad",
                "fingerprint": result.analysis.fingerprint,
                "fix": result.analysis.suggested_fix,
            })

        if result.success:
            ctx.sha = result.commit_sha
            await asyncio.sleep(15)
            new_run = await self._gh_monitor.get_latest_run_for_sha(result.commit_sha)
            if new_run:
                ctx.workflow_run_id = new_run["id"]
            sm.on_recovery_fix_pushed()
        else:
            sm.force_escalate(f"Nomad repair failed: {result.error}")

    async def _handle_post_deploy_verification(
        self, ctx: EventContext, sm: StateMachine
    ):
        """Run health checks and smoke tests against production."""
        # Give service a moment to start
        await asyncio.sleep(20)

        verify_result = await self._health.verify(retries=3, delay=15)

        if verify_result.healthy:
            sm.on_verification_passed()
        else:
            fingerprint = verify_result.fingerprint()
            ctx.ci_logs += f"\n\nVERIFICATION RESULT:\n{verify_result.as_text()}"
            sm.on_verification_failed(fingerprint)

    async def _handle_recovery_loop(self, ctx: EventContext, sm: StateMachine):
        """Collect all logs and trigger a full repair cycle."""
        nomad_logs = await self._nomad.collect_failure_logs(
            self.settings.nomad.job_id
        )
        verify_text = ctx.ci_logs  # contains verification failure details

        repair = RepairEngine(
            settings=self.settings,
            analyzer=self._analyzer,
            repo_local_path=self._repo_path,
        )
        attempt = ctx.get_retry("verify")
        result = await repair.repair_post_deploy_failure(
            health_result=verify_text,
            smoke_results=verify_text,
            nomad_logs=nomad_logs,
            sha=ctx.sha,
            attempt=attempt,
        )

        if result.analysis:
            ctx.fix_attempts.append({
                "attempt": attempt,
                "stage": "recovery",
                "fingerprint": result.analysis.fingerprint,
                "fix": result.analysis.suggested_fix,
            })

        if result.success:
            ctx.sha = result.commit_sha
            await asyncio.sleep(15)
            new_run = await self._gh_monitor.get_latest_run_for_sha(result.commit_sha)
            if new_run:
                ctx.workflow_run_id = new_run["id"]
            sm.on_recovery_fix_pushed()
        else:
            sm.force_escalate(f"Recovery repair failed: {result.error}")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _attempt_rollback(self):
        """Try to rollback Nomad job to previous healthy version."""
        try:
            versions = await self._nomad.get_job_versions(
                self.settings.nomad.job_id
            )
            lookback = self.settings.nomad.rollback_version_lookback
            # Find last stable version
            stable = [v for v in versions if v.get("Stable", False)]
            if stable:
                target_version = stable[0].get("Version", 0)
                logger.info(f"Rolling back to Nomad job version {target_version}")
                await self._nomad.rollback_job(
                    self.settings.nomad.job_id, target_version
                )
            else:
                logger.warning("No stable Nomad version found for rollback")
        except Exception as e:
            logger.error(f"Rollback failed: {e}")

    def _fingerprint_from_logs(self, logs: str) -> str:
        """Extract a short stable fingerprint from log text."""
        import re
        import hashlib

        # Try to find a specific error line
        patterns = [
            r"(Error|Exception|FAILED|FATAL|error):\s*(.{0,100})",
            r"assert\s+(.{0,80})",
            r"exit code (\d+)",
        ]
        for pattern in patterns:
            m = re.search(pattern, logs, re.IGNORECASE)
            if m:
                raw = m.group(0).strip()[:120]
                # Normalize line numbers to make fingerprint stable
                raw = re.sub(r"line \d+", "line N", raw)
                raw = re.sub(r":\d+:", ":N:", raw)
                return raw.replace(" ", "_")[:80]

        # Fallback: hash of last 500 chars
        tail = logs[-500:].encode()
        return "hash:" + hashlib.md5(tail).hexdigest()[:12]

    async def _prepare_local_repo(self):
        """Clone the target repository to a temp directory."""
        settings = self.settings
        token = settings.github.token
        owner = settings.github.owner
        repo = settings.github.repo
        branch = settings.github.main_branch

        clone_url = f"https://{token}@github.com/{owner}/{repo}.git"
        tmp_dir = tempfile.mkdtemp(prefix="rca-repo-")
        logger.info(f"Cloning {owner}/{repo} to {tmp_dir}")

        repo_obj = git.Repo.clone_from(
            clone_url,
            tmp_dir,
            branch=branch,
            depth=50,
        )
        self._repo_path = tmp_dir
        logger.info(f"Repository ready at {tmp_dir}")
