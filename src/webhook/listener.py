"""
FastAPI webhook listener.

Validates HMAC-SHA256 signatures from GitHub, parses events,
and pushes them onto the internal event queue.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from src.config import get_settings
from src.queue.event_queue import EventQueue, RawEvent

logger = logging.getLogger(__name__)

SUPPORTED_EVENTS = {
    "push",
    "pull_request",
    "workflow_run",
    "check_suite",
    "check_run",
}


def create_app(queue: EventQueue) -> FastAPI:
    app = FastAPI(title="Release Closure Agent Webhook Listener")
    settings = get_settings()

    # ------------------------------------------------------------------
    # Signature validation
    # ------------------------------------------------------------------

    def _validate_signature(body: bytes, sig_header: str) -> bool:
        if not sig_header or not sig_header.startswith("sha256="):
            return False
        expected = hmac.new(
            settings.webhook.secret.encode(),
            body,
            hashlib.sha256
        ).hexdigest()
        received = sig_header.removeprefix("sha256=")
        return hmac.compare_digest(expected, received)

    # ------------------------------------------------------------------
    # Routes
    # ------------------------------------------------------------------

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "queue_size": queue.size()}

    @app.post("/webhook/github")
    async def github_webhook(
        request: Request,
        x_github_event: Optional[str] = Header(default=None),
        x_hub_signature_256: Optional[str] = Header(default=None),
        x_github_delivery: Optional[str] = Header(default=None),
    ):
        body = await request.body()

        # Validate signature
        if not _validate_signature(body, x_hub_signature_256 or ""):
            logger.warning("Rejected webhook: invalid signature")
            raise HTTPException(status_code=401, detail="Invalid signature")

        event_type = x_github_event or "unknown"
        delivery_id = x_github_delivery or str(uuid.uuid4())

        if event_type not in SUPPORTED_EVENTS:
            logger.debug(f"Ignoring unsupported event type: {event_type}")
            return JSONResponse({"status": "ignored", "event": event_type})

        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid JSON payload")

        raw = RawEvent(
            delivery_id=delivery_id,
            event_type=event_type,
            payload=payload,
        )

        if _should_process(event_type, payload, settings):
            await queue.put(raw)
            logger.info(f"Queued event: {event_type} delivery={delivery_id}")
            return JSONResponse({"status": "queued", "delivery_id": delivery_id})
        else:
            logger.debug(f"Event {event_type}/{delivery_id} filtered out")
            return JSONResponse({"status": "filtered"})

    return app


def _should_process(event_type: str, payload: dict, settings) -> bool:
    """
    Filter events to only those the agent should act on.
    """
    main_branch = settings.github.main_branch

    if event_type == "push":
        ref = payload.get("ref", "")
        return ref == f"refs/heads/{main_branch}"

    if event_type == "pull_request":
        action = payload.get("action", "")
        return action in ("opened", "synchronize", "reopened")

    if event_type == "workflow_run":
        run = payload.get("workflow_run", {})
        # Act on completed runs targeting main
        return (
            payload.get("action") == "completed"
            and run.get("head_branch") == main_branch
        )

    if event_type == "check_run":
        check = payload.get("check_run", {})
        return (
            payload.get("action") in ("completed",)
            and check.get("conclusion") in ("failure", "cancelled")
        )

    if event_type == "check_suite":
        suite = payload.get("check_suite", {})
        return (
            payload.get("action") == "completed"
            and suite.get("conclusion") in ("failure",)
            and suite.get("head_branch") == main_branch
        )

    return False
