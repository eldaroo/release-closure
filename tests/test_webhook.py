"""
Unit tests for the webhook listener — signature validation and event filtering.
"""
import hashlib
import hmac
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.queue.event_queue import EventQueue, RawEvent
from src.webhook.listener import _should_process, create_app


WEBHOOK_SECRET = "test-secret-123"


def _sign(body: bytes, secret: str) -> str:
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={sig}"


def make_settings(secret=WEBHOOK_SECRET, main_branch="main"):
    s = MagicMock()
    s.webhook.secret = secret
    s.github.main_branch = main_branch
    return s


class TestSignatureValidation:
    def setup_method(self):
        self.queue = MagicMock(spec=EventQueue)
        self.queue.size.return_value = 0
        self.queue.put = AsyncMock()

    def _make_client(self):
        with patch("src.webhook.listener.get_settings", return_value=make_settings()):
            app = create_app(self.queue)
            return TestClient(app, raise_server_exceptions=True)

    def test_valid_signature_accepted(self):
        client = self._make_client()
        payload = json.dumps({
            "ref": "refs/heads/main",
            "after": "abc123",
        }).encode()
        sig = _sign(payload, WEBHOOK_SECRET)

        resp = client.post(
            "/webhook/github",
            content=payload,
            headers={
                "X-GitHub-Event": "push",
                "X-Hub-Signature-256": sig,
                "X-GitHub-Delivery": "test-delivery-1",
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 200

    def test_invalid_signature_rejected(self):
        client = self._make_client()
        payload = json.dumps({"ref": "refs/heads/main", "after": "abc"}).encode()
        resp = client.post(
            "/webhook/github",
            content=payload,
            headers={
                "X-GitHub-Event": "push",
                "X-Hub-Signature-256": "sha256=badhash",
                "Content-Type": "application/json",
            },
        )
        assert resp.status_code == 401

    def test_missing_signature_rejected(self):
        client = self._make_client()
        payload = json.dumps({"ref": "refs/heads/main"}).encode()
        resp = client.post(
            "/webhook/github",
            content=payload,
            headers={"X-GitHub-Event": "push", "Content-Type": "application/json"},
        )
        assert resp.status_code == 401

    def test_healthz_endpoint(self):
        client = self._make_client()
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"


class TestEventFiltering:
    def _settings(self):
        return make_settings(main_branch="main")

    def test_push_to_main_accepted(self):
        assert _should_process("push", {"ref": "refs/heads/main"}, self._settings())

    def test_push_to_feature_rejected(self):
        assert not _should_process(
            "push", {"ref": "refs/heads/feature/foo"}, self._settings()
        )

    def test_pr_opened_accepted(self):
        assert _should_process(
            "pull_request",
            {"action": "opened", "pull_request": {"head": {"sha": "abc"}}},
            self._settings(),
        )

    def test_pr_closed_rejected(self):
        assert not _should_process(
            "pull_request",
            {"action": "closed", "pull_request": {}},
            self._settings(),
        )

    def test_workflow_run_completed_accepted(self):
        assert _should_process(
            "workflow_run",
            {
                "action": "completed",
                "workflow_run": {"head_branch": "main", "conclusion": "failure"},
            },
            self._settings(),
        )

    def test_workflow_run_requested_rejected(self):
        assert not _should_process(
            "workflow_run",
            {
                "action": "requested",
                "workflow_run": {"head_branch": "main"},
            },
            self._settings(),
        )

    def test_check_run_failure_accepted(self):
        assert _should_process(
            "check_run",
            {
                "action": "completed",
                "check_run": {"conclusion": "failure"},
            },
            self._settings(),
        )

    def test_check_run_success_rejected(self):
        assert not _should_process(
            "check_run",
            {
                "action": "completed",
                "check_run": {"conclusion": "success"},
            },
            self._settings(),
        )

    def test_unsupported_event_type_rejected(self):
        assert not _should_process("star", {"action": "created"}, self._settings())
