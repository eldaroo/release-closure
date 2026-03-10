"""
Release Closure Agent — entry point.

Starts:
  1. FastAPI webhook listener (via uvicorn)
  2. Persistent worker loop (asyncio task)
  3. State store initialization
  4. Crash recovery for in-flight events
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

import structlog
import uvicorn

from src.config import get_settings
from src.queue.event_queue import EventQueue
from src.state.persistence import StateStore
from src.webhook.listener import create_app
from src.worker import Worker


def _configure_logging(level: str):
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.StackInfoRenderer(),
            structlog.dev.set_exc_info,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.dev.ConsoleRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelName(level)
        ),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
    )
    logging.basicConfig(
        level=logging.getLevelName(level),
        format="%(asctime)s %(levelname)s %(name)s — %(message)s",
    )


async def main():
    config_path = os.environ.get("RCA_CONFIG", "config/settings.yaml")
    settings = get_settings(config_path)

    _configure_logging(settings.agent.log_level)
    logger = logging.getLogger(__name__)
    logger.info(f"Starting Release Closure Agent: {settings.agent.name}")

    # --- State store ---
    db_path = settings.agent.state_db_path
    store = StateStore(db_path)
    await store.initialize()

    # --- Event queue ---
    queue_db = str(Path(db_path).parent / "queue.db")
    queue = EventQueue(db_path=queue_db)
    await queue.initialize()

    # --- Crash recovery ---
    active_events = await store.load_active()
    if active_events:
        logger.info(f"Recovered {len(active_events)} in-flight events from persistence")
        # Re-queue so worker processes them
        from src.queue.event_queue import RawEvent
        for ctx, state in active_events:
            raw = RawEvent(
                delivery_id=ctx.event_id,
                event_type=ctx.event_type,
                payload={
                    "after": ctx.sha,
                    "ref": f"refs/heads/{ctx.branch}",
                    "_recovered": True,
                    "_state": state.value,
                },
            )
            await queue.put(raw)

    # --- Worker ---
    worker = Worker(settings=settings, queue=queue, store=store)

    # --- FastAPI app ---
    app = create_app(queue)

    # --- Run both concurrently ---
    config = uvicorn.Config(
        app=app,
        host=settings.webhook.host,
        port=settings.webhook.port,
        log_level=settings.agent.log_level.lower(),
        access_log=True,
    )
    server = uvicorn.Server(config)

    logger.info(
        f"Webhook listener starting on "
        f"{settings.webhook.host}:{settings.webhook.port}"
    )

    # Graceful shutdown
    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()

    def _handle_signal():
        logger.info("Shutdown signal received")
        shutdown_event.set()
        server.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _handle_signal)

    await asyncio.gather(
        server.serve(),
        worker.run(),
        return_exceptions=True,
    )


if __name__ == "__main__":
    asyncio.run(main())
