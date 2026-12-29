"""Receives GitHub's workflow_run webhook. Nothing is parsed before the signature is checked."""
import hashlib
import hmac
import json
import re
from collections.abc import Callable

from fastapi import FastAPI, HTTPException, Request

from .config import Settings
from .ledger import Ledger

MAX_BODY = 1_000_000


def signature_ok(secret: str, body: bytes, header: str | None) -> bool:
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), (header or "").encode())


def failed_commit(payload: dict, settings: Settings) -> tuple[str, int] | None:
    """(sha, run id) if this is a failed push build of our own main branch.

    A pull request from a fork can use a branch that is also called main, so the
    branch name alone proves nothing.
    """
    try:
        run = payload["workflow_run"]
        ours = (payload["action"] == "completed" and run["conclusion"] == "failure"
                and run["event"] == "push" and run["head_branch"] == settings.main_branch
                and payload["repository"]["full_name"] == settings.repo
                and run["head_repository"]["full_name"] == settings.repo)
        sha, run_id = run["head_sha"], run["id"]
    except (KeyError, TypeError):
        return None
    if ours and isinstance(run_id, int) and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha):
        return sha, run_id
    return None


def create_app(settings: Settings, secret: str, ledger: Ledger, enqueue: Callable[[str, int], None]) -> FastAPI:
    if len(secret) < 16:
        raise ValueError("the webhook secret must have at least 16 characters")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/webhook/github", status_code=202)
    async def receive(request: Request) -> dict:
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                raise HTTPException(413)
        if not signature_ok(secret, body, request.headers.get("x-hub-signature-256")):
            raise HTTPException(401, "bad signature")
        try:
            payload = json.loads(body)
        except ValueError:
            raise HTTPException(400, "not JSON") from None
        found = failed_commit(payload, settings)
        if not found:
            return {"status": "ignored"}
        # Keyed on the signed commit, not the unsigned delivery id, so a replay does nothing.
        if not ledger.receive(*found):
            return {"status": "duplicate"}
        enqueue(*found)
        return {"status": "queued"}

    return app
