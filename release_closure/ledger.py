"""Append-only decision log. The attempt cap is counted from it, so restarts do not reset the cap."""
import json
import sqlite3
import threading
from datetime import UTC, datetime

_SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, sha TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_received ON decisions (sha) WHERE event = 'received';
CREATE TRIGGER IF NOT EXISTS no_update BEFORE UPDATE ON decisions BEGIN SELECT RAISE(ABORT, 'append-only'); END;
CREATE TRIGGER IF NOT EXISTS no_delete BEFORE DELETE ON decisions BEGIN SELECT RAISE(ABORT, 'append-only'); END;
"""
FINAL = ("proposed", "escalated")


class Ledger:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.executescript(_SCHEMA)

    def record(self, sha: str, event: str, **detail) -> None:
        with self._lock:
            self._db.execute("INSERT INTO decisions (at, sha, event, detail) VALUES (?, ?, ?, ?)",
                             (datetime.now(UTC).isoformat(timespec="seconds"), sha, event,
                              json.dumps(detail)))

    def receive(self, sha: str, run_id: int) -> bool:
        """False if this commit was already received: one commit gets one budget."""
        try:
            self.record(sha, "received", run_id=run_id)
            return True
        except sqlite3.IntegrityError:
            return False

    def entries(self, sha: str | None = None) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT at, sha, event, detail FROM decisions "
                                    "WHERE ?1 IS NULL OR sha = ?1 ORDER BY id", (sha,)).fetchall()
        return [{"at": at, "sha": s, "event": event, **json.loads(detail)} for at, s, event, detail in rows]

    def attempts(self, sha: str) -> int:
        return sum(e["event"] == "attempt" for e in self.entries(sha))

    def is_closed(self, sha: str) -> bool:
        return any(e["event"] in FINAL for e in self.entries(sha))

    def unfinished(self) -> list[tuple[str, int]]:
        return [(e["sha"], e["run_id"]) for e in self.entries()
                if e["event"] == "received" and not self.is_closed(e["sha"])]

    def close(self) -> None:
        self._db.close()
