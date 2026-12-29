import pytest

from demo.fakes import BROKEN, FIXED, GOOD_PATCH, TESTS, WORKFLOW, diff, make_settings
from release_closure.config import load
from release_closure.policy import Change, violations
from release_closure.workspace import GitError

NEW_TEST = "def test_new():\n    assert True\n"


def check(shared_repo, patch, **limits):
    space, sha = shared_repo
    with space.worktree(sha) as tree:
        return violations(space.stage(tree, patch), make_settings(space.clone, **limits))


def test_source_edit_and_new_test_are_allowed(shared_repo):
    assert check(shared_repo, GOOD_PATCH + diff("tests/test_new.py", "", NEW_TEST)) == []


@pytest.mark.parametrize(("patch", "reason"), [
    (diff(".github/workflows/deploy.yml", WORKFLOW, WORKFLOW + "x: 1\n"), "protected file"),
    (diff("src/conftest.py", "", "x = 1\n"), "protected file"),
    (diff("tests/conftest.py", "", "x = 1\n"), "protected file"),
    (diff("src/.env", "", "x=1\n"), "protected file"),
    (diff("src/Setup.py", "", "x = 1\n"), "protected file"),
    (diff("README.md", "", "hello\n"), "outside the allowed directories"),
    (diff("srcs/x.py", "", "x = 1\n"), "outside the allowed directories"),
    (diff("tests/test_cart.py", TESTS, TESTS.replace("90", "-900")), "existing tests may not be changed"),
    (diff("tests/random.py", "", "x = 1\n"), "only new test files"),
    (diff("src/test_x.py", "", NEW_TEST), "only new test files"),
    ("diff --git a/src/cart.py b/src/cart.py\ndeleted file mode 100644\n--- a/src/cart.py\n+++ /dev/null\n"
     "@@ -1,3 +0,0 @@\n" + "".join("-" + line for line in BROKEN.splitlines(True)), "not deleted"),
    ("diff --git a/src/cart.py b/src/cart.py\nold mode 100644\nnew mode 100755\n", "file mode 100755"),
    ("diff --git a/src/link.py b/src/link.py\nnew file mode 120000\n--- /dev/null\n+++ b/src/link.py\n"
     "@@ -0,0 +1 @@\n+/etc/passwd\n\\ No newline at end of file\n", "file mode 120000"),
])
def test_forbidden_changes(shared_repo, patch, reason):
    assert any(reason in v for v in check(shared_repo, patch)), check(shared_repo, patch)


def test_a_rename_counts_as_a_deletion(shared_repo):
    patch = ("diff --git a/tests/test_cart.py b/src/old.py\nsimilarity index 100%\n"
             "rename from tests/test_cart.py\nrename to src/old.py\n")
    assert any("not deleted" in v for v in check(shared_repo, patch))


@pytest.mark.parametrize("path", ["../outside.py", "/tmp/outside.py", ".git/hooks/pre-commit", "src/../../x.py"])
def test_git_refuses_paths_outside_the_tree(shared_repo, path):
    with pytest.raises(GitError):
        check(shared_repo, diff(path, "", "x = 1\n"))


def test_size_limits(shared_repo):
    big = diff("src/big.py", "", "x = 1\n" * 11)
    assert check(shared_repo, big, max_changed_lines=11) == []
    assert any("lines changed" in v for v in check(shared_repo, big, max_changed_lines=10))
    two = GOOD_PATCH + diff("src/b.py", "", "x = 1\n")
    assert check(shared_repo, two, max_files=2) == []
    assert any("files changed" in v for v in check(shared_repo, two, max_files=1))


def test_binary_and_empty_changes_are_refused(tmp_path):
    settings = make_settings(tmp_path)
    assert violations([], settings)
    assert any("binary" in v for v in violations([Change("src/a.bin", "A", "000000", "100644", None)], settings))


@pytest.mark.parametrize("bad", [{"allow": ("",)}, {"allow": ()}, {"allow": ("./",)}, {"allow": (".github/",)},
                                 {"allow": ("../x/",)}, {"allow": ("src",)}, {"max_attempts": 0},
                                 {"test_command": ("pytest",)}])
def test_unsafe_settings_are_rejected(tmp_path, bad):
    with pytest.raises(ValueError):
        make_settings(tmp_path, **bad)


def test_example_config_loads_and_a_misspelled_key_does_not(tmp_path):
    assert load("config.example.toml").max_attempts == 3
    (tmp_path / "c.toml").write_text('repo = "a/b"\nclone_path = "x"\nmax_atempts = 1\n')
    with pytest.raises(TypeError):
        load(tmp_path / "c.toml")


def test_fixture_fix_is_one_line():
    assert FIXED != BROKEN and GOOD_PATCH.count("\n+ ") == 1
