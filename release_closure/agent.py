"""One failing commit in; one proposal or one call to a human out."""
import logging
import re
import time
from collections.abc import Callable, Iterable
from pathlib import PurePosixPath
from typing import Protocol

from .config import Settings
from .ledger import Ledger
from .model import Model, Reply, build_prompt
from .policy import is_denied, is_test, violations
from .text import clean, fence
from .workspace import GitError, TestRun, Workspace, reproduces, run_tests, test_problems

log = logging.getLogger(__name__)
BRANCH_PREFIX = "rca/fix-"


class Hub(Protocol):
    """Where failures come from and proposals go. There is no method that writes to main."""
    main_ref: str

    def sync(self) -> None: ...
    def failed_log(self, run_id: int) -> str: ...
    def propose(self, branch: str, commit: str, title: str, body: str) -> str: ...
    def call_human(self, title: str, body: str) -> str: ...


class Stop(Exception):
    """A decision to give up on this commit now and call a human."""


class Agent:
    def __init__(self, settings: Settings, hub: Hub, model: Model, ledger: Ledger,
                 secrets: Iterable[str] = (), sleep: Callable[[float], None] = time.sleep):
        self.settings, self.hub, self.model, self.ledger = settings, hub, model, ledger
        self.space = Workspace(settings.clone_path)
        self._secrets, self._sleep = tuple(secrets), sleep

    def handle(self, sha: str, run_id: int) -> str:
        """Returns 'proposed', 'escalated', 'escalation_failed' or 'closed'."""
        if self.ledger.is_closed(sha):
            return "closed"
        try:
            url = self._repair(sha, run_id)
        except Exception as error:  # anything unexpected ends with a human, never with a push
            if not isinstance(error, Stop):
                log.exception("unexpected error on %s", sha)
            reason = str(error) if isinstance(error, Stop) else f"{type(error).__name__}: {error}"
            return self._escalate(sha, run_id, self._clean(reason, 1500))
        self.ledger.record(sha, "proposed", url=url)
        return "proposed"

    def _repair(self, sha: str, run_id: int) -> str:
        s = self.settings
        if self.ledger.attempts(sha) >= s.max_attempts:
            raise Stop(f"the limit of {s.max_attempts} attempts was already used")
        self.hub.sync()
        if not self.space.is_on_branch(sha, self.hub.main_ref):
            raise Stop(f"{sha[:8]} is not on {s.main_branch}")

        with self.space.worktree(sha) as tree:
            before = run_tests(tree, s.test_command, s.test_timeout_seconds)
        self.ledger.record(sha, "baseline", exit_code=before.exit_code, tests=len(before.cases),
                           failing=sorted(before.having("failed", "error"))[:20])
        if before.exit_code is None:
            raise Stop("the tests time out here even without a patch")
        if not reproduces(before):
            raise Stop("the failure does not reproduce here, so a fix could not be checked")

        ci_log = self._clean(self.hub.failed_log(run_id), 30_000)
        files = self._relevant_files(sha, ci_log)
        refusals = [f"- {reason}" for e in self.ledger.entries(sha) if e["event"] == "refused"
                    for reason in e["reasons"]]
        while (number := self.ledger.attempts(sha) + 1) <= s.max_attempts:
            self.ledger.record(sha, "attempt", number=number)  # before the call, so a crash still counts
            reply = self.model.propose(build_prompt(ci_log, files, refusals))
            diagnosis = self._clean(reply.diagnosis, 1500)
            self.ledger.record(sha, "model_reply", number=number, diagnosis=diagnosis,
                               patch=self._clean(reply.patch, 50_000))
            if not reply.patch.strip():
                raise Stop(f"the model proposed no fix. It said:\n{diagnosis}")
            commit, reasons, after = self._try(sha, reply, before)
            if not reasons:
                self.ledger.record(sha, "accepted", number=number, commit=commit, tests=len(after.cases))
                return self._propose(sha, run_id, number, commit, diagnosis, before, after)
            self.ledger.record(sha, "refused", number=number, reasons=reasons)
            refusals += [f"- {r}" for r in reasons]
            if after:
                refusals.append(self._clean(after.output, 3000))
        raise Stop(f"no acceptable fix in {s.max_attempts} attempts")

    def _try(self, sha: str, reply: Reply, before: TestRun) -> tuple[str, list[str], TestRun | None]:
        s = self.settings
        with self.space.worktree(sha) as tree:
            try:
                changes = self.space.stage(tree, reply.patch)
            except GitError as error:
                return "", [self._clean(f"the patch does not apply: {error}", 600)], None
            if reasons := violations(changes, s):
                return "", reasons, None
            # Commit first, test second: files the test run writes can never reach the proposal.
            commit = self.space.commit(tree, f"Proposed fix for the failing build at {sha[:8]}")
            after = run_tests(tree, s.test_command, s.test_timeout_seconds)
        return commit, [self._clean(p, 1000) for p in test_problems(before, after)], after

    def _propose(self, sha: str, run_id: int, number: int, commit: str, diagnosis: str,
                 before: TestRun, after: TestRun) -> str:
        fixed = sorted(before.having("failed", "error"))
        body = (f"CI run {run_id} failed at {sha}. This change was written by a model. Review it before merging.\n\n"
                f"Failing before the change:\n{fence(self._clean(chr(10).join(fixed[:20]), 2000))}\n\n"
                f"After it, {len(after.having('passed'))} tests pass and none fail.\n\n"
                f"The model's diagnosis (unverified):\n{fence(diagnosis)}\n")
        return self.hub.propose(f"{BRANCH_PREFIX}{sha[:12]}-{number}", commit,
                                f"Proposed fix for failing build at {sha[:8]}", body)

    def _escalate(self, sha: str, run_id: int, reason: str) -> str:
        refused = [f"attempt {e['number']}: {r}" for e in self.ledger.entries(sha)
                   if e["event"] == "refused" for r in e["reasons"]]
        body = (f"CI run {run_id} failed at {sha} and the agent stopped.\n\nReason:\n{fence(reason)}\n\n"
                f"Refused patches:\n{fence(chr(10).join(refused) or 'none')}\n\nNothing was pushed to "
                f"{self.settings.main_branch}.\n")
        for tried in range(3):
            try:
                url = self.hub.call_human(f"Build failing at {sha[:8]} needs a person", body)
                self.ledger.record(sha, "escalated", reason=reason, url=url)
                return "escalated"
            except Exception as error:
                log.critical("could not reach a human about %s: %s", sha, type(error).__name__)
                if tried < 2:
                    self._sleep(5 * 4**tried)
        # Left open: the next start tries again.
        self.ledger.record(sha, "escalation_failed", reason=reason)
        return "escalation_failed"

    def _relevant_files(self, sha: str, ci_log: str) -> dict[str, str]:
        """Files named in the log, then source modules those files or the log mention.

        Read from the commit, not from disk, and only from directories the model may work in.
        """
        def allowed(path: str) -> bool:
            return not is_denied(path) and (path.startswith(self.settings.allow) or is_test(path, self.settings))

        tracked = [p for p in self.space.files_at(sha) if allowed(p)]
        seen = ci_log.replace("\\", "/")
        found = {p: self._read(sha, p) for p in [p for p in tracked if p in seen][:10]}
        words = set(re.findall(r"\w+", seen + "\n".join(found.values())))
        for path in tracked:
            if len(found) < 15 and not is_test(path, self.settings) and PurePosixPath(path).stem in words:
                found.setdefault(path, self._read(sha, path))
        return found

    def _read(self, sha: str, path: str) -> str:
        content = self.space.read_at(sha, path)
        return content if len(content) <= 20_000 else content[:20_000] + "\n[rest cut]"

    def _clean(self, text: str, limit: int) -> str:
        return clean(text, limit, self._secrets)
