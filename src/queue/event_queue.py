"""
Thread-safe asyncio event queue with optional SQLite-backed persistence.

Provides:
  - put()     – non-blocking enqueue
  - get()     – blocking dequeue (used by worker)
  - size()    – current depth (for /healthz)
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import aiosqlite

logger = logging.getLogger(__name__)


@dataclass
class RawEvent:
    event_type: str
    payload: dict
    delivery_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    received_at: float = field(default_factory=time.time)

    def to_json(self) -> str:
        return json.dumps({
            "event_type": self.event_type,
            "payload": self.payload,
            "delivery_id": self.delivery_id,
            "received_at": self.received_at,
        })

    @staticmethod
    def from_json(s: str) -> "RawEvent":
        d = json.loads(s)
        return RawEvent(**d)


class EventQueue:
    """
    Combines an in-memory asyncio.Queue with a SQLite backing store
    so that events survive process restarts.
    """

    def __init__(self, db_path: Optional[str] = None, maxsize: int = 1000):
        self._q: asyncio.Queue[RawEvent] = asyncio.Queue(maxsize=maxsize)
        self._db_path = db_path

    async def initialize(self):
        if self._db_path:
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
            async with aiosqlite.connect(self._db_path) as db:
                await db.execute("""
                    CREATE TABLE IF NOT EXISTS pending_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        delivery_id TEXT UNIQUE,
                        data TEXT NOT NULL,
                        created_at REAL NOT NULL
                    )
                """)
                await db.commit()
            await self._reload_persisted()

    async def _reload_persisted(self):
        """On startup, re-enqueue any events that were not yet processed."""
        async with aiosqlite.connect(self._db_path) as db:
            async with db.execute(
                "SELECT delivery_id, data FROM pending_events ORDER BY id"
            ) as cur:
                rows = await cur.fetchall()
        count = 0
        for delivery_id, data in rows:
            try:
                ev = RawEvent.from_json(data)
                await self._q.put(ev)
                count += 1
            except Exception as e:
                logger.warning(f"Could not reload event {delivery_id}: {e}")
        if count:
            logger.info(f"Reloaded {count} pending events from persistence")

    async def put(self, event: RawEvent):
        if self._db_path:
            async with aiosqlite.connect(self._db_path) as db:
                await db.execute(
                    "INSERT OR IGNORE INTO pending_events (delivery_id, data, created_at)"
                    " VALUES (?, ?, ?)",
                    (event.delivery_id, event.to_json(), event.received_at)
                )
                await db.commit()
        await self._q.put(event)

    async def get(self) -> RawEvent:
        return await self._q.get()

    async def ack(self, delivery_id: str):
        """Call after processing to remove from persistence."""
        if self._db_path:
            async with aiosqlite.connect(self._db_path) as db:
                await db.execute(
                    "DELETE FROM pending_events WHERE delivery_id=?",
                    (delivery_id,)
                )
                await db.commit()
        self._q.task_done()

    def size(self) -> int:
        return self._q.qsize()
