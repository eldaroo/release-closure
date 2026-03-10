"""
Deterministic state machine for the Release Closure Agent.

State transitions are explicit and exhaustive — every transition is a named method
so that the audit log is clear and the graph is easy to reason about.
"""
from __future__ import annotations

import enum
import time
from dataclasses import dataclass, field
from typing import Optional


class State(str, enum.Enum):
    IDLE = "Idle"
    EVENT_RECEIVED = "EventReceived"
    CI_RUNNING = "CIRunning"
    CI_FAILED = "CIFailed"
    FIXING_CI = "FixingCI"
    DEPLOY_RUNNING = "DeployRunning"
    DEPLOY_FAILED = "DeployFailed"
    NOMAD_ALLOCATION_FAILURE = "NomadAllocationFailure"
    POST_DEPLOY_VERIFICATION = "PostDeployVerification"
    RECOVERY_LOOP = "RecoveryLoop"
    ESCALATE = "Escalate"
    SUCCESS = "Success"


# Which states are terminal (worker stops looping for current event)
TERMINAL_STATES = {State.ESCALATE, State.SUCCESS}


@dataclass
class EventContext:
    """Carries all mutable state for a single event lifecycle."""
    event_id: str
    event_type: str          # push | pull_request | workflow_run | check_run
    sha: str
    branch: str
    pr_number: Optional[int] = None
    workflow_run_id: Optional[int] = None

    # Retry counters per stage
    retry_counts: dict = field(default_factory=dict)
    # Fingerprint → count of times seen
    fingerprint_counts: dict = field(default_factory=dict)

    # Accumulated diagnostics
    ci_logs: str = ""
    nomad_logs: str = ""
    error_summary: str = ""
    fix_attempts: list = field(default_factory=list)

    # Timing
    started_at: float = field(default_factory=time.monotonic)

    def increment_retry(self, stage: str) -> int:
        self.retry_counts[stage] = self.retry_counts.get(stage, 0) + 1
        return self.retry_counts[stage]

    def get_retry(self, stage: str) -> int:
        return self.retry_counts.get(stage, 0)

    def record_fingerprint(self, fp: str) -> int:
        self.fingerprint_counts[fp] = self.fingerprint_counts.get(fp, 0) + 1
        return self.fingerprint_counts[fp]

    def elapsed_minutes(self) -> float:
        return (time.monotonic() - self.started_at) / 60.0


class StateMachine:
    """
    Manages state for a single event lifecycle.

    Transitions are pure (no I/O) — they validate guards and return the next state.
    The worker loop calls the appropriate handler for the current state.
    """

    def __init__(self, ctx: EventContext, max_retries: int = 5,
                 max_identical_fingerprints: int = 2,
                 time_budget_minutes: float = 120.0):
        self.ctx = ctx
        self.max_retries = max_retries
        self.max_identical_fingerprints = max_identical_fingerprints
        self.time_budget_minutes = time_budget_minutes
        self.state = State.EVENT_RECEIVED
        self._history: list[tuple[State, str]] = [(State.EVENT_RECEIVED, "init")]

    # ------------------------------------------------------------------
    # Transition helpers
    # ------------------------------------------------------------------

    def _transition(self, new_state: State, reason: str = "") -> State:
        self._history.append((new_state, reason))
        self.state = new_state
        return new_state

    def _check_time_budget(self) -> bool:
        """Returns True if time budget is NOT exhausted."""
        return self.ctx.elapsed_minutes() < self.time_budget_minutes

    def _check_retry_budget(self, stage: str) -> bool:
        """Returns True if retry budget is NOT exhausted for the stage."""
        return self.ctx.get_retry(stage) < self.max_retries

    def _check_fingerprint(self, fp: str) -> bool:
        """Returns True if fingerprint has NOT been seen too many times."""
        count = self.ctx.fingerprint_counts.get(fp, 0)
        return count < self.max_identical_fingerprints

    # ------------------------------------------------------------------
    # State transitions (called by worker after I/O operations)
    # ------------------------------------------------------------------

    def on_ci_started(self) -> State:
        return self._transition(State.CI_RUNNING, "CI workflow triggered")

    def on_ci_passed(self) -> State:
        return self._transition(State.DEPLOY_RUNNING, "CI passed → start deploy")

    def on_ci_failed(self, fingerprint: str) -> State:
        stage = "ci"
        fp_ok = self._check_fingerprint(fingerprint)
        retry_ok = self._check_retry_budget(stage)
        time_ok = self._check_time_budget()

        if not fp_ok:
            return self._transition(State.ESCALATE,
                f"Fingerprint '{fingerprint}' repeated ≥{self.max_identical_fingerprints}x")
        if not retry_ok:
            return self._transition(State.ESCALATE,
                f"CI retry budget exhausted ({self.max_retries})")
        if not time_ok:
            return self._transition(State.ESCALATE,
                f"Time budget exhausted ({self.time_budget_minutes}m)")

        self.ctx.increment_retry(stage)
        self.ctx.record_fingerprint(fingerprint)
        return self._transition(State.CI_FAILED, f"CI failed: {fingerprint}")

    def on_fix_ready(self) -> State:
        return self._transition(State.FIXING_CI, "Fix committed and pushed")

    def on_fix_pushed(self) -> State:
        return self._transition(State.CI_RUNNING, "Re-triggered CI after fix")

    def on_deploy_started(self) -> State:
        return self._transition(State.DEPLOY_RUNNING, "Deploy workflow running")

    def on_deploy_success(self) -> State:
        return self._transition(State.POST_DEPLOY_VERIFICATION,
                                "Deploy finished → verify")

    def on_deploy_failed(self, fingerprint: str) -> State:
        stage = "deploy"
        if not self._check_fingerprint(fingerprint):
            return self._transition(State.ESCALATE,
                f"Deploy fingerprint '{fingerprint}' repeated")
        if not self._check_retry_budget(stage):
            return self._transition(State.ESCALATE, "Deploy retry budget exhausted")
        if not self._check_time_budget():
            return self._transition(State.ESCALATE, "Time budget exhausted")

        self.ctx.increment_retry(stage)
        self.ctx.record_fingerprint(fingerprint)
        return self._transition(State.DEPLOY_FAILED, f"Deploy failed: {fingerprint}")

    def on_nomad_allocation_failed(self, fingerprint: str) -> State:
        stage = "nomad"
        if not self._check_fingerprint(fingerprint):
            return self._transition(State.ESCALATE, f"Nomad fingerprint repeated")
        if not self._check_retry_budget(stage):
            return self._transition(State.ESCALATE, "Nomad retry budget exhausted")
        if not self._check_time_budget():
            return self._transition(State.ESCALATE, "Time budget exhausted")

        self.ctx.increment_retry(stage)
        self.ctx.record_fingerprint(fingerprint)
        return self._transition(State.NOMAD_ALLOCATION_FAILURE,
                                f"Nomad alloc failed: {fingerprint}")

    def on_verification_passed(self) -> State:
        return self._transition(State.SUCCESS, "Production verified healthy")

    def on_verification_failed(self, fingerprint: str) -> State:
        stage = "verify"
        if not self._check_fingerprint(fingerprint):
            return self._transition(State.ESCALATE, "Verification fingerprint repeated")
        if not self._check_retry_budget(stage):
            return self._transition(State.ESCALATE, "Verification retry budget exhausted")
        if not self._check_time_budget():
            return self._transition(State.ESCALATE, "Time budget exhausted")

        self.ctx.increment_retry(stage)
        self.ctx.record_fingerprint(fingerprint)
        return self._transition(State.RECOVERY_LOOP,
                                f"Verification failed: {fingerprint}")

    def on_recovery_fix_pushed(self) -> State:
        return self._transition(State.DEPLOY_RUNNING, "Recovery fix pushed → redeploy")

    def force_escalate(self, reason: str) -> State:
        return self._transition(State.ESCALATE, reason)

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def history(self) -> list[tuple[State, str]]:
        return list(self._history)

    def summary(self) -> str:
        lines = [f"Event: {self.ctx.event_id} | Branch: {self.ctx.branch} | SHA: {self.ctx.sha[:8]}"]
        lines.append(f"Current state: {self.state.value}")
        lines.append(f"Elapsed: {self.ctx.elapsed_minutes():.1f}m")
        lines.append(f"Retries: {self.ctx.retry_counts}")
        lines.append(f"Fingerprints: {self.ctx.fingerprint_counts}")
        return "\n".join(lines)
