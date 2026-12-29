"""The GitHub adapter against a fake API and a local bare repository."""
import json
from types import SimpleNamespace

import httpx
import pytest

from release_closure.github import GitHub
from release_closure.model import ClaudeModel
from release_closure.text import clean, fence
from release_closure.workspace import GitError


@pytest.fixture
def github(repo, tmp_path):
    space, sha = repo
    remote = str(tmp_path / "remote.git")
    space.git("clone", "--quiet", "--bare", ".", remote)
    sent = []

    def answer(request):
        sent.append(request)
        path = request.url.path
        if path.endswith("/runs/7/jobs"):
            return httpx.Response(200, json={"jobs": [{"id": 1, "name": "test", "conclusion": "failure"},
                                                      {"id": 2, "name": "lint", "conclusion": "success"}]})
        if path.endswith("/jobs/1/logs"):
            return httpx.Response(302, headers={"Location": "https://logs.example.invalid/1"})
        if request.url.host == "logs.example.invalid":
            return httpx.Response(200, text="the log")
        return httpx.Response(201, json={"html_url": "https://example.invalid/1"})

    hub = GitHub("example/shop", "main", "token-value", space, remote=remote,
                 client=httpx.Client(transport=httpx.MockTransport(answer)))
    return hub, space, sha, remote, sent


def test_reads_failed_jobs_and_keeps_the_token_on_github(github):
    hub, *_, sent = github
    assert hub.failed_log(7) == "job test\nthe log"
    assert "authorization" not in sent[-1].headers and "authorization" in sent[0].headers


def test_proposal_is_a_new_branch_and_a_draft_pull_request(github):
    hub, space, sha, remote, sent = github
    hub.sync()
    assert space.is_on_branch(sha, hub.main_ref)
    hub.propose("rca/fix-1", sha, "title", "body")
    assert space.git("ls-remote", remote, "refs/heads/rca/fix-1").startswith(sha)
    pull = json.loads(sent[-1].content)
    assert (pull["head"], pull["base"], pull["draft"]) == ("rca/fix-1", "main", True)
    assert "token-value" not in (space.clone / ".git/config").read_text()


@pytest.mark.parametrize("branch", ["main", "release", "refs/heads/main"])
def test_no_other_branch_can_be_pushed(github, branch):
    hub, _, sha, _, sent = github
    with pytest.raises(PermissionError):
        hub.propose(branch, sha, "t", "b")
    assert sent == []


def test_an_existing_branch_is_not_overwritten(github):
    hub, space, sha, remote, _ = github
    other = space.git("-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit-tree", "-m", "x",
                      f"{sha}^{{tree}}").strip()
    hub.propose("rca/fix-1", sha, "t", "b")
    with pytest.raises(GitError):
        hub.propose("rca/fix-1", other, "t", "b")
    assert space.git("ls-remote", remote, "refs/heads/rca/fix-1").startswith(sha)


def test_model_reply_is_parsed_and_a_cut_reply_is_an_error():
    text = SimpleNamespace(type="text", text='{"diagnosis": "d", "patch": "p"}')
    reply = SimpleNamespace(stop_reason="end_turn", content=[text])
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **_: reply))
    assert ClaudeModel("m", client).propose("x").patch == "p"
    reply.stop_reason = "max_tokens"
    with pytest.raises(ValueError):
        ClaudeModel("m", client).propose("x")


def test_untrusted_text_is_cleaned_and_fenced():
    assert clean("\x1b[31mred\x1b[0m\u202e\x00 https://me:pw123@host", 100) == "red https://[redacted]@host"
    assert "KEY" not in clean("-----BEGIN RSA PRIVATE KEY-----\nabc", 100)
    assert clean("abcdef", 3).endswith("\ndef")
    assert fence("a\n```\n@everyone").startswith("````text")
