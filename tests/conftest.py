import shutil

import pytest

from demo.fakes import make_repo
from release_closure.workspace import Workspace


@pytest.fixture(scope="session")
def shared_repo(tmp_path_factory):
    """For tests that only open worktrees. Building it once keeps the suite fast."""
    return make_repo(tmp_path_factory.mktemp("shared") / "repo")


@pytest.fixture
def repo(shared_repo, tmp_path):
    space, sha = shared_repo
    shutil.copytree(space.clone, tmp_path / "repo")
    return Workspace(tmp_path / "repo"), sha
