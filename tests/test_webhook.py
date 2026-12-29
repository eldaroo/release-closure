import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from demo.fakes import make_settings
from release_closure.ledger import Ledger
from release_closure.webhook import MAX_BODY, create_app

SECRET = "a-long-enough-secret"
SHA = "a" * 40


@pytest.fixture
def hook(tmp_path):
    jobs = []
    app = create_app(make_settings(tmp_path), SECRET, Ledger(str(tmp_path / "s.db")), lambda *j: jobs.append(j))
    client = TestClient(app)

    def send(body, signature=None):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        good = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        return client.post("/webhook/github", content=body,
                           headers={"X-Hub-Signature-256": good if signature is None else signature})
    return send, jobs


def payload(**run):
    return {"action": "completed", "repository": {"full_name": "example/shop"},
            "workflow_run": {"id": 5, "event": "push", "conclusion": "failure", "head_branch": "main",
                             "head_sha": SHA, "head_repository": {"full_name": "example/shop"}, **run}}


def test_signed_failure_is_queued_once(hook):
    send, jobs = hook
    assert send(payload()).json() == {"status": "queued"}
    assert send(payload()).json() == {"status": "duplicate"}
    assert send(payload(id=6)).json() == {"status": "duplicate"}
    assert jobs == [(SHA, 5)]


@pytest.mark.parametrize("signature", ["", "sha256=", "sha256=" + "0" * 64, "sha1=abc"])
def test_bad_signature_is_rejected(hook, signature):
    send, jobs = hook
    assert send(payload(), signature).status_code == 401
    assert jobs == []


def test_signature_covers_the_body(hook):
    send, jobs = hook
    other = "sha256=" + hmac.new(SECRET.encode(), b"{}", hashlib.sha256).hexdigest()
    assert send(payload(), other).status_code == 401
    assert jobs == []


@pytest.mark.parametrize("run", [
    {"conclusion": "success"}, {"event": "pull_request"}, {"head_branch": "feature"},
    {"head_repository": {"full_name": "stranger/shop"}}, {"head_repository": None},
    {"head_sha": "--upload-pack=x"}, {"id": "5"},
])
def test_other_runs_are_ignored(hook, run):
    send, jobs = hook
    assert send(payload(**run)).json() == {"status": "ignored"}
    assert jobs == []


@pytest.mark.parametrize("body", [[], {}, {"workflow_run": 1}])
def test_odd_payloads_are_ignored(hook, body):
    assert hook[0](body).json() == {"status": "ignored"}


def test_not_json_and_too_large(hook):
    assert hook[0](b"{").status_code == 400
    assert hook[0](b" " * (MAX_BODY + 1)).status_code == 413


def test_short_secret_is_refused(tmp_path):
    with pytest.raises(ValueError):
        create_app(make_settings(tmp_path), "", Ledger(":memory:"), print)
