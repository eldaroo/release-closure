"""Git and test runs, always in a throwaway worktree."""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .policy import Change

REPORT = ".rca-report.xml"
_ENV_KEPT = ("PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP")


class GitError(RuntimeError):
    pass


def bare_env() -> dict[str, str]:
    """An allowlist, so the agent's tokens never reach git hooks, tests or proposed code."""
    return {k: v for k, v in os.environ.items() if k.upper() in _ENV_KEPT}


@dataclass
class TestRun:
    __test__ = False  # not a pytest class
    exit_code: int | None  # None when it timed out
    output: str
    cases: dict[str, str] = field(default_factory=dict)  # id -> passed | failed | error | skipped

    def having(self, *statuses: str) -> set[str]:
        return {name for name, status in self.cases.items() if status in statuses}


class Workspace:
    def __init__(self, clone: str | Path):
        self.clone = Path(clone)

    def git(self, *args: str, cwd: Path | None = None, stdin: str | None = None,
            env: dict[str, str] | None = None) -> str:
        safe = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
        done = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false",
             "-c", "commit.gpgsign=false", *args],
            cwd=cwd or self.clone, input=(stdin or "").encode(), capture_output=True, timeout=300,
            env={**bare_env(), **safe, **(env or {})},
        )
        if done.returncode:
            raise GitError(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()[-500:]}")
        return done.stdout.decode(errors="replace")

    def is_on_branch(self, sha: str, ref: str) -> bool:
        try:
            self.git("merge-base", "--is-ancestor", sha, ref)
            return True
        except GitError:
            return False

    def files_at(self, sha: str) -> list[str]:
        return [f for f in self.git("ls-tree", "-r", "-z", "--name-only", sha).split("\0") if f]

    def read_at(self, sha: str, path: str) -> str:
        return self.git("show", f"{sha}:{path}")

    @contextmanager
    def worktree(self, sha: str) -> Iterator[Path]:
        parent = Path(tempfile.mkdtemp(prefix="rca-"))
        tree = parent / "tree"
        try:
            self.git("worktree", "add", "--detach", str(tree), sha)
            yield tree
        finally:
            shutil.rmtree(parent, ignore_errors=True)
            self.git("worktree", "prune")

    def stage(self, tree: Path, patch: str) -> list[Change]:
        """Apply the patch and report what git staged. git itself refuses paths outside the tree."""
        self.git("apply", "--index", "--recount", "--whitespace=nowarn", "-", cwd=tree,
                 stdin=patch if patch.endswith("\n") else patch + "\n")
        diff = ("diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv", "-z")
        lines: dict[str, int | None] = {}
        for row in self.git(*diff, "--numstat", cwd=tree).split("\0"):
            if row:
                added, deleted, path = row.split("\t", 2)
                lines[path] = None if added == "-" else int(added) + int(deleted)
        raw = self.git(*diff, "--raw", cwd=tree).split("\0")
        changes = []
        for meta, path in zip(raw[::2], raw[1::2], strict=False):
            old_mode, new_mode, _, _, status = meta.lstrip(":").split(" ")
            changes.append(Change(path, status[0], old_mode, new_mode, lines[path]))
        return changes

    def commit(self, tree: Path, message: str) -> str:
        self.git("-c", "user.name=Release Closure Agent", "-c", "user.email=rca@example.invalid",
                 "commit", "--quiet", "-m", message, cwd=tree)
        return self.git("rev-parse", "HEAD", cwd=tree).strip()


def run_tests(tree: Path, command: tuple[str, ...], timeout: int) -> TestRun:
    argv = [part.replace("{report}", REPORT) for part in command]
    with tempfile.TemporaryDirectory(prefix="rca-home-", ignore_cleanup_errors=True) as home, \
            tempfile.TemporaryFile() as out:
        env = {**bare_env(), "HOME": home, "USERPROFILE": home, "PYTHONDONTWRITEBYTECODE": "1", "CI": "true"}
        proc = subprocess.Popen(argv, cwd=tree, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT, start_new_session=True)
        code: int | None
        try:
            code = proc.wait(timeout)
        except subprocess.TimeoutExpired:
            code = None
        _kill_group(proc)
        out.seek(max(0, out.seek(0, os.SEEK_END) - 200_000))
        output = out.read().decode(errors="replace")
    return TestRun(code, output, _read_report(tree / REPORT) if code is not None else {})


def _kill_group(proc: subprocess.Popen) -> None:
    """Also stops children the tests left running (on Windows, only after a timeout)."""
    if sys.platform != "win32":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif proc.poll() is None:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    proc.wait()


def _read_report(path: Path) -> dict[str, str]:
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 20_000_000:
        return {}
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return {}
    rank = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}
    cases: dict[str, str] = {}
    for case in root.iter("testcase"):
        tags = {child.tag for child in case}
        status = ("error" if "error" in tags else "failed" if "failure" in tags
                  else "skipped" if "skipped" in tags else "passed")
        name = f"{case.get('classname') or ''}::{case.get('name') or ''}"
        if rank[status] >= rank.get(cases.get(name, "passed"), 0):
            cases[name] = status
    return cases


def reproduces(before: TestRun) -> bool:
    return bool(before.exit_code) and bool(before.having("failed", "error"))


def test_problems(before: TestRun, after: TestRun) -> list[str]:
    """Why the patched run does not count as fixed. Exit code 0 alone is not enough."""
    if after.exit_code is None:
        return ["the tests timed out"]
    if not after.cases:
        return ["the test run produced no report"]
    found = []
    if after.exit_code != 0:
        found.append(f"the test command exited with {after.exit_code}")
    if broken := after.having("failed", "error"):
        found.append(f"tests still failing: {_some(broken)}")
    passed = after.having("passed")
    # A module that failed to import is a single "::module" error case, handled below.
    unloaded = {name for name in before.having("error") if name.startswith("::")}
    if lost := (before.having("passed", "failed", "error") - unloaded - passed - broken):
        found.append(f"tests that ran before no longer run: {_some(lost)}")
    if skipped := (after.having("skipped") - before.having("skipped", "passed", "failed")):
        found.append(f"tests newly skipped: {_some(skipped)}")
    for module in sorted(name.removeprefix("::") for name in unloaded):
        if not any(name.startswith((module + "::", module + ".")) for name in passed):
            found.append(f"no test from {module} passes")
    return found


test_problems.__test__ = False  # type: ignore[attr-defined]


def _some(names: set[str]) -> str:
    return ", ".join(sorted(names)[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
