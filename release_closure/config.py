"""Settings from a TOML file. Secrets come from the environment only."""
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    repo: str  # "owner/name"
    clone_path: str  # an existing clone the agent may use; nothing else should use it
    main_branch: str = "main"
    # Where the model may edit files, and where it may add (never edit) tests.
    allow: tuple[str, ...] = ("src/",)
    tests_dir: str = "tests/"
    max_files: int = 5
    max_changed_lines: int = 200
    max_attempts: int = 3
    # Must write a JUnit XML report to {report}; an exit code alone is not trusted.
    test_command: tuple[str, ...] = ("python", "-m", "pytest", "-q", "--junitxml={report}")
    test_timeout_seconds: int = 600
    state_db: str = "state.db"
    model: str = "claude-opus-5-6"
    host: str = "127.0.0.1"
    port: int = 8080

    def __post_init__(self):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", self.repo):
            raise ValueError("repo must look like owner/name")
        for d in (*self.allow, self.tests_dir):
            if not re.fullmatch(r"(?:[\w-][\w.-]*/)+", d):
                raise ValueError(f"{d!r}: directories must be relative, not hidden, and end in '/'")
        if not self.allow:
            raise ValueError("allow must name at least one directory")
        if not any("{report}" in part for part in self.test_command):
            raise ValueError("test_command must contain {report}")
        for name in ("max_files", "max_changed_lines", "max_attempts", "test_timeout_seconds"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be at least 1")


def load(path: str | Path) -> Settings:
    raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    # An unknown key raises TypeError: a misspelled limit must not be ignored.
    return Settings(**{k: tuple(v) if isinstance(v, list) else v for k, v in raw.items()})
