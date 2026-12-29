"""What a proposed patch may touch.

The rules run on what git actually staged, not on what the patch text or the
model says it changes.
"""
import re
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

from .config import Settings

# Refused at any depth, even inside an allowed directory. These files change how
# code or tests are run, or tend to hold secrets.
_DENIED = (
    ".*", "conftest.py", "pytest.ini", "tox.ini", "noxfile.py", "setup.py", "setup.cfg",
    "pyproject.toml", "requirements*.txt", "package*.json", "makefile", "dockerfile*", "*.pth",
    "sitecustomize.py", "usercustomize.py", "*.pem", "*.key", "*.p12", "id_rsa*",
    "*secret*", "*credential*",
)
_TEST_FILE = ("test_*.py", "*_test.py")


@dataclass(frozen=True)
class Change:
    path: str
    status: str  # git's letter: A added, M modified, D deleted, T type changed
    old_mode: str
    new_mode: str
    lines: int | None  # added + deleted, None for a binary file


def is_denied(path: str) -> bool:
    return any(fnmatchcase(part.lower(), pat) for part in PurePosixPath(path).parts for pat in _DENIED)


def is_test(path: str, settings: Settings) -> bool:
    name = PurePosixPath(path).name.lower()
    return path.startswith(settings.tests_dir) or any(fnmatchcase(name, p) for p in _TEST_FILE)


def violations(changes: list[Change], settings: Settings) -> list[str]:
    """Reasons to refuse. An empty list means the patch may be tested."""
    if not changes:
        return ["the patch changes nothing"]
    found = []
    for c in changes:
        if not re.fullmatch(r"[\w./ -]+", c.path, re.ASCII) or is_denied(c.path):
            found.append(f"{c.path!a}: protected file")
        elif is_test(c.path, settings):
            if c.status != "A":
                found.append(f"{c.path}: existing tests may not be changed")
            elif not (c.path.startswith(settings.tests_dir)
                      and any(fnmatchcase(PurePosixPath(c.path).name, p) for p in _TEST_FILE)):
                found.append(f"{c.path}: only new test files under {settings.tests_dir} may be added")
        elif not c.path.startswith(settings.allow):
            found.append(f"{c.path}: outside the allowed directories {list(settings.allow)}")
        if c.status not in ("A", "M"):
            found.append(f"{c.path!a}: files may be added or edited, not deleted or replaced")
        elif c.new_mode != ("100644" if c.status == "A" else c.old_mode) or c.new_mode in ("120000", "160000"):
            found.append(f"{c.path!a}: file mode {c.new_mode} (links and mode changes are refused)")
        if c.lines is None:
            found.append(f"{c.path!a}: binary content")
    if len(changes) > settings.max_files:
        found.append(f"{len(changes)} files changed, the limit is {settings.max_files}")
    total = sum(c.lines or 0 for c in changes)
    if total > settings.max_changed_lines:
        found.append(f"{total} lines changed, the limit is {settings.max_changed_lines}")
    return found
