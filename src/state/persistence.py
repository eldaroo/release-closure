"""
SQLite-backed persistence for event lifecycle state.

Ensures crash recovery: if the agent restarts, in-progress events
are reloaded and continued.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import List, Optional

import aiosqlite

from src.state.machine import EventContext, State


_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS events (
    event_id    TEXT PRIMARY KEY,
    event_type  TEXT NOT NULL,
    sha         TEXT NOT NULL,
    branch      TEXT NOT NULL,
    pr_number   INTEGER,
    state       TEXT NOT NULL,
    context_json TEXT NOT NULL,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
"""


class StateStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    async def initialize(self):
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(_CREATE_TABLE)
            await db.commit()

    async def upsert(self, ctx: EventContext, state: State):
        now = time.time()
        ctx_data = {
            "retry_counts": ctx.retry_counts,
            "fingerprint_counts": ctx.fingerprint_counts,
            "ci_logs": ctx.ci_logs[-10_000:],    # cap stored log size
            "nomad_logs": ctx.nomad_logs[-10_000:],
            "error_summary": ctx.error_summary,
            "fix_attempts": ctx.fix_attempts,
            "workflow_run_id": ctx.workflow_run_id,
        }
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("""
                INSERT INTO events
                    (event_id, event_type, sha, branch, pr_number, state,
                     context_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    state=excluded.state,
                    context_json=excluded.context_json,
                    updated_at=excluded.updated_at
            """, (
                ctx.event_id, ctx.event_type, ctx.sha, ctx.branch,
                ctx.pr_number, state.value, json.dumps(ctx_data),
                now, now,
            ))
            await db.commit()

    async def load_active(self) -> List[tuple[EventContext, State]]:
        """Load all non-terminal events for crash recovery."""
        terminal = {State.ESCALATE.value, State.SUCCESS.value}
        results = []
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT * FROM events WHERE state NOT IN (?,?)",
                tuple(terminal)
            ) as cursor:
                rows = await cursor.fetchall()
        for row in rows:
            (event_id, event_type, sha, branch, pr_number, state_str,
             ctx_json, created_at, updated_at) = row
            ctx = EventContext(
                event_id=event_id,
                event_type=event_type,
                sha=sha,
                branch=branch,
                pr_number=pr_number,
            )
            data = json.loads(ctx_json)
            ctx.retry_counts = data.get("retry_counts", {})
            ctx.fingerprint_counts = data.get("fingerprint_counts", {})
            ctx.ci_logs = data.get("ci_logs", "")
            ctx.nomad_logs = data.get("nomad_logs", "")
            ctx.error_summary = data.get("error_summary", "")
            ctx.fix_attempts = data.get("fix_attempts", [])
            ctx.workflow_run_id = data.get("workflow_run_id")
            results.append((ctx, State(state_str)))
        return results

    async def mark_terminal(self, event_id: str, state: State):
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE events SET state=?, updated_at=? WHERE event_id=?",
                (state.value, time.time(), event_id)
            )
            await db.commit()
