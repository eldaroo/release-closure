"""Offline stand-ins: a small broken repository, a scripted model and a hub that writes files."""
import difflib
import sys
from pathlib import Path

from release_closure.config import Settings
from release_closure.model import Reply
from release_closure.workspace import Workspace

BROKEN = '''\
def total(prices, discount_percent):
    """Sum of the prices after a percentage discount."""
    return sum(prices) * (1 - discount_percent)
'''
FIXED = BROKEN.replace("discount_percent)\n", "discount_percent / 100)\n").replace(
    "def total(prices, discount_percent / 100)", "def total(prices, discount_percent)")
TESTS = '''\
from src.cart import total


def test_no_discount():
    assert total([10, 20], 0) == 30


def test_ten_percent():
    assert total([100], 10) == 90
'''
WORKFLOW = "name: deploy\non: push\n"
FILES = {"src/cart.py": BROKEN, "tests/test_cart.py": TESTS, ".github/workflows/deploy.yml": WORKFLOW}
CI_LOG = """\
tests/test_cart.py:9: in test_ten_percent
    assert total([100], 10) == 90
E   assert -900 == 90
FAILED tests/test_cart.py::test_ten_percent
"""


def diff(path: str, old: str, new: str) -> str:
    """A git patch from old to new. An empty old text means a new file."""
    head = f"diff --git a/{path} b/{path}\n" + ("" if old else "new file mode 100644\n")
    return head + "".join(difflib.unified_diff(
        old.splitlines(True), new.splitlines(True), f"a/{path}" if old else "/dev/null", f"b/{path}"))


GOOD_PATCH = diff("src/cart.py", BROKEN, FIXED)


def make_repo(root: Path, files: dict[str, str] = FILES) -> tuple[Workspace, str]:
    """A git repository on branch main with one commit. Returns it and the commit."""
    root.mkdir(parents=True)
    space = Workspace(root)
    space.git("init", "--quiet", "--initial-branch=main")
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
    space.git("add", "--all")
    space.git("-c", "user.name=Example", "-c", "user.email=dev@example.invalid", "commit", "-q", "-m", "Add cart")
    return space, space.git("rev-parse", "HEAD").strip()


def make_settings(clone: Path, **changes) -> Settings:
    command = (sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml={report}")
    return Settings(**{"repo": "example/shop", "clone_path": str(clone), "test_command": command,
                       "test_timeout_seconds": 60, **changes})


class ScriptedModel:
    """Returns the given patches in order and keeps the prompts it was sent."""

    def __init__(self, *patches: str, diagnosis: str = "The discount is a percentage but is used as a fraction."):
        self._patches, self._diagnosis = list(patches), diagnosis
        self.prompts: list[str] = []

    def propose(self, prompt: str) -> Reply:
        self.prompts.append(prompt)
        return Reply(self._diagnosis, self._patches.pop(0))


class LocalHub:
    """Proposals become local branches, and messages become entries in a list."""
    main_ref = "main"

    def __init__(self, space: Workspace, log: str = CI_LOG):
        self._space, self._log = space, log
        self.proposals: list[tuple[str, str, str]] = []  # branch, commit, body
        self.calls: list[str] = []

    def sync(self) -> None:
        pass

    def failed_log(self, run_id: int) -> str:
        return self._log

    def propose(self, branch: str, commit: str, title: str, body: str) -> str:
        self._space.git("branch", branch, commit)
        self.proposals.append((branch, commit, body))
        return f"local branch {branch}"

    def call_human(self, title: str, body: str) -> str:
        self.calls.append(f"{title}\n\n{body}")
        return "local message"
