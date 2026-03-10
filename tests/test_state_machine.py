"""
Unit tests for the deterministic state machine.
"""
import pytest

from src.state.machine import EventContext, State, StateMachine


def make_sm(**kwargs) -> StateMachine:
    ctx = EventContext(
        event_id="test-event-1",
        event_type="push",
        sha="abc123def456",
        branch="main",
    )
    defaults = dict(max_retries=5, max_identical_fingerprints=2, time_budget_minutes=120)
    defaults.update(kwargs)
    return StateMachine(ctx=ctx, **defaults)


class TestHappyPath:
    def test_full_success(self):
        sm = make_sm()
        assert sm.state == State.EVENT_RECEIVED
        sm.on_ci_started()
        assert sm.state == State.CI_RUNNING
        sm.on_ci_passed()
        assert sm.state == State.DEPLOY_RUNNING
        sm.on_deploy_success()
        assert sm.state == State.POST_DEPLOY_VERIFICATION
        sm.on_verification_passed()
        assert sm.state == State.SUCCESS
        assert sm.is_terminal()

    def test_success_is_terminal(self):
        sm = make_sm()
        sm.on_ci_started()
        sm.on_ci_passed()
        sm.on_deploy_success()
        sm.on_verification_passed()
        assert sm.is_terminal()


class TestCIFailureRetry:
    def test_ci_failure_increments_retry(self):
        sm = make_sm()
        sm.on_ci_started()
        sm.on_ci_failed("ImportError:foo")
        assert sm.state == State.CI_FAILED
        assert sm.ctx.retry_counts.get("ci") == 1

    def test_ci_failure_escalates_after_max_retries(self):
        sm = make_sm(max_retries=3)
        sm.on_ci_started()
        for i in range(3):
            sm.on_ci_failed(f"unique_fp_{i}")
            sm.on_fix_ready()
            sm.on_fix_pushed()  # back to CI_RUNNING
        # 4th failure should escalate (retry budget = 3)
        sm.on_ci_failed("unique_fp_x")
        assert sm.state == State.ESCALATE
        assert sm.is_terminal()

    def test_repeated_fingerprint_escalates(self):
        sm = make_sm(max_identical_fingerprints=2)
        sm.on_ci_started()
        sm.on_ci_failed("same_fp")
        assert sm.state == State.CI_FAILED
        sm.on_fix_ready()
        sm.on_fix_pushed()
        sm.on_ci_failed("same_fp")
        assert sm.state == State.CI_FAILED
        sm.on_fix_ready()
        sm.on_fix_pushed()
        # Third occurrence of same fingerprint → escalate
        sm.on_ci_failed("same_fp")
        assert sm.state == State.ESCALATE

    def test_fix_ready_transitions_correctly(self):
        sm = make_sm()
        sm.on_ci_started()
        sm.on_ci_failed("some_fp")
        sm.on_fix_ready()
        assert sm.state == State.FIXING_CI
        sm.on_fix_pushed()
        assert sm.state == State.CI_RUNNING


class TestDeployFailure:
    def test_deploy_failure_triggers_repair(self):
        sm = make_sm()
        sm.on_ci_started()
        sm.on_ci_passed()
        sm.on_deploy_failed("nomad_deploy_failed:failed")
        assert sm.state == State.DEPLOY_FAILED

    def test_deploy_failure_escalates_after_budget(self):
        sm = make_sm(max_retries=2)
        sm.on_ci_started()
        sm.on_ci_passed()
        sm.on_deploy_failed("fp_a")
        sm.on_nomad_allocation_failed("fp_a")
        sm.on_recovery_fix_pushed()
        sm.on_deploy_failed("fp_b")
        sm.on_nomad_allocation_failed("fp_b")
        sm.on_recovery_fix_pushed()
        # Retry budget exhausted for "nomad"
        sm.on_nomad_allocation_failed("fp_c")
        assert sm.state == State.ESCALATE


class TestVerificationFailure:
    def test_verification_failure_enters_recovery(self):
        sm = make_sm()
        sm.on_ci_started()
        sm.on_ci_passed()
        sm.on_deploy_success()
        sm.on_verification_failed("health_endpoint_failed")
        assert sm.state == State.RECOVERY_LOOP

    def test_recovery_fix_pushed_retriggers_deploy(self):
        sm = make_sm()
        sm.on_ci_started()
        sm.on_ci_passed()
        sm.on_deploy_success()
        sm.on_verification_failed("smoke_fail")
        sm.on_recovery_fix_pushed()
        assert sm.state == State.DEPLOY_RUNNING


class TestEscalation:
    def test_force_escalate(self):
        sm = make_sm()
        sm.force_escalate("Manual override")
        assert sm.state == State.ESCALATE
        assert sm.is_terminal()

    def test_history_recorded(self):
        sm = make_sm()
        sm.on_ci_started()
        sm.on_ci_passed()
        history = sm.history()
        assert len(history) >= 3
        states = [h[0] for h in history]
        assert State.EVENT_RECEIVED in states
        assert State.CI_RUNNING in states
        assert State.DEPLOY_RUNNING in states
