"""Durable conflict registry, plans, operations and schedule marks (SQLite)."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

STATUSES = ("OPEN", "ACKNOWLEDGED", "IGNORED", "SCHEDULED", "REPAIRING", "RESOLVED", "FAILED", "ROLLED_BACK")
# Operation states. The journal is written before each step, so a restart can
# tell a plan that never touched anything from one that must be rolled back.
FINISHED = {"RESOLVED", "FAILED", "ROLLED_BACK", "CANCELLED", "MANUAL_INTERVENTION"}
SAFE_TO_DROP = {"PREPARING", "BACKUP"}
KEEP_OPERATIONS = 100
# Only a readable Compose project can confirm that one of these is gone.
MODEL_ONLY = {"ipam", "container_name", "missing_network", "missing_volume", "missing_path", "static_ip"}


class ConflictError(ValueError):
    """A stable code plus safe parameters. Never carries command output or secrets."""

    def __init__(self, code: str, **params: Any) -> None:
        super().__init__(code)
        self.code, self.params = code, params


def digest(value: Any) -> str:
    raw = value if isinstance(value, bytes) else json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(raw).hexdigest()


class ConflictStore:
    def __init__(self, path: Path | str) -> None:
        self.path, self.lock = Path(path), threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS conflicts(id TEXT PRIMARY KEY, data TEXT NOT NULL, status TEXT NOT NULL,
                    ignored INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, notified REAL,
                    first_seen REAL NOT NULL, last_seen REAL NOT NULL, resolved_at REAL);
                CREATE TABLE IF NOT EXISTS plans(id TEXT PRIMARY KEY, created REAL NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY, target TEXT NOT NULL, state TEXT NOT NULL,
                    created REAL NOT NULL, updated REAL NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, operation TEXT NOT NULL, at REAL NOT NULL,
                    state TEXT NOT NULL, code TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS marks(name TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @contextmanager
    def db(self):
        with self.lock, closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db

    # Marks: settings, last scan and claimed schedule times.
    def mark(self, name: str, default: Any = None) -> Any:
        with self.db() as db:
            row = db.execute("SELECT value FROM marks WHERE name=?", (name,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_mark(self, name: str, value: Any) -> None:
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO marks VALUES(?,?)", (name, json.dumps(value)))

    # Registry
    @staticmethod
    def _conflict(row: sqlite3.Row) -> dict[str, Any]:
        return {**json.loads(row["data"]), "id": row["id"], "status": row["status"], "attempts": row["attempts"],
                "first_seen": row["first_seen"], "last_seen": row["last_seen"], "resolved_at": row["resolved_at"]}

    def record_scan(self, findings: list[dict[str, Any]], *, host_complete: bool, blind: set[str] = frozenset(),
                    now: float | None = None) -> list[dict[str, Any]]:
        """Deduplicate by fingerprint and return conflicts that are new or came back.

        An incomplete scan never resolves what it could not look at.
        """
        now, fresh = time.time() if now is None else now, []
        with self.db() as db:
            known = {row["id"]: row for row in db.execute("SELECT * FROM conflicts")}
            seen = set()
            for item in findings:
                key = item["id"]
                seen.add(key)
                data, row = json.dumps({k: v for k, v in item.items() if k != "id"}), known.get(key)
                if row is None:
                    db.execute("INSERT INTO conflicts(id,data,status,first_seen,last_seen) VALUES(?,?,?,?,?)", (key, data, "OPEN", now, now))
                    fresh.append(key)
                    continue
                status, attempts = row["status"], row["attempts"]
                if status == "RESOLVED":
                    status, attempts = ("IGNORED" if row["ignored"] else "OPEN"), 0
                    if not row["ignored"]:
                        fresh.append(key)
                db.execute("UPDATE conflicts SET data=?,status=?,attempts=?,last_seen=?,resolved_at=NULL WHERE id=?",
                           (data, status, attempts, now, key))
            for key, row in known.items():
                if key in seen or row["status"] in {"RESOLVED", "REPAIRING"}:
                    continue
                data = json.loads(row["data"])
                if (data.get("needs_host") and not host_complete) or (data.get("type") in MODEL_ONLY and data.get("project") in blind):
                    continue
                db.execute("UPDATE conflicts SET status='RESOLVED',resolved_at=? WHERE id=?", (now, key))
            db.execute("DELETE FROM conflicts WHERE status='RESOLVED' AND ignored=0 AND resolved_at<?", (now - 90 * 86400,))
        return [self.get(key) for key in fresh]

    def conflicts(self) -> list[dict[str, Any]]:
        with self.db() as db:
            return [self._conflict(row) for row in db.execute("SELECT * FROM conflicts ORDER BY first_seen")]

    def get(self, key: str) -> dict[str, Any]:
        with self.db() as db:
            row = db.execute("SELECT * FROM conflicts WHERE id=?", (key,)).fetchone()
        if row is None:
            raise ConflictError("conflict_unknown")
        return self._conflict(row)

    def set_status(self, keys: list[str], status: str, *, attempt: bool = False) -> None:
        if status not in STATUSES:
            raise ConflictError("state_invalid")
        with self.db() as db:
            for key in keys:
                db.execute("UPDATE conflicts SET status=?,ignored=?,attempts=attempts+?,resolved_at=? WHERE id=?",
                           (status, int(status == "IGNORED"), int(attempt), time.time() if status == "RESOLVED" else None, key))

    def claim_notice(self, key: str, now: float, quiet: float = 86400) -> bool:
        """At most one alert a day for a conflict that keeps coming back."""
        with self.db() as db:
            return db.execute("UPDATE conflicts SET notified=? WHERE id=? AND (notified IS NULL OR notified<?)",
                              (now, key, now - quiet)).rowcount == 1

    # Plans
    def save_plan(self, plan: dict[str, Any]) -> dict[str, Any]:
        with self.db() as db:
            db.execute("DELETE FROM plans WHERE created<?", (time.time() - 86400,))
            db.execute("INSERT OR REPLACE INTO plans VALUES(?,?,?)", (plan["id"], plan["created"], json.dumps(plan)))
        return plan

    def plan(self, key: str) -> dict[str, Any]:
        with self.db() as db:
            row = db.execute("SELECT data FROM plans WHERE id=?", (key,)).fetchone()
        if row is None:
            raise ConflictError("plan_unknown")
        return json.loads(row[0])

    def drop_plan(self, key: str) -> bool:
        with self.db() as db:
            return db.execute("DELETE FROM plans WHERE id=?", (key,)).rowcount == 1

    # Operations
    def begin(self, target: str, data: dict[str, Any]) -> str:
        key, now = uuid.uuid4().hex, time.time()
        with self.db() as db:
            for row in db.execute("SELECT state FROM operations WHERE target=?", (target,)):
                if row["state"] == "MANUAL_INTERVENTION":
                    raise ConflictError("intervention_required", name=target)
                if row["state"] not in FINISHED:
                    raise ConflictError("target_locked", name=target)
            db.execute("INSERT INTO operations VALUES(?,?,?,?,?,?)", (key, target, "PREPARING", now, now, json.dumps(data)))
            db.execute("INSERT INTO events(operation,at,state,code) VALUES(?,?,?,?)", (key, now, "PREPARING", "started"))
        return key

    def advance(self, key: str, state: str, code: str = "", **data: Any) -> None:
        with self.db() as db:
            row = db.execute("SELECT data FROM operations WHERE id=?", (key,)).fetchone()
            now = time.time()
            db.execute("UPDATE operations SET state=?,updated=?,data=? WHERE id=?", (state, now, json.dumps({**json.loads(row[0]), **data}), key))
            db.execute("INSERT INTO events(operation,at,state,code) VALUES(?,?,?,?)", (key, now, state, code))

    def operation(self, key: str) -> dict[str, Any]:
        with self.db() as db:
            row = db.execute("SELECT * FROM operations WHERE id=?", (key,)).fetchone()
            if row is None:
                raise ConflictError("operation_unknown")
            events = [dict(item) for item in db.execute("SELECT at,state,code FROM events WHERE operation=? ORDER BY seq", (key,))]
        return {**json.loads(row["data"]), "id": key, "target": row["target"], "state": row["state"],
                "created": row["created"], "updated": row["updated"], "events": events}

    def operations(self, limit: int = 30) -> list[dict[str, Any]]:
        with self.db() as db:
            keys = [row[0] for row in db.execute("SELECT id FROM operations ORDER BY created DESC, rowid DESC LIMIT ?", (limit,))]
        return [self.operation(key) for key in keys]

    def unfinished(self) -> list[dict[str, Any]]:
        with self.db() as db:
            rows = db.execute("SELECT id,state FROM operations ORDER BY created").fetchall()
        return [self.operation(row["id"]) for row in rows if row["state"] not in FINISHED]

    def expired_operations(self) -> list[str]:
        """Forget old finished operations and return their IDs for backup cleanup."""
        with self.db() as db:
            rows = db.execute("SELECT id,state FROM operations ORDER BY created DESC, rowid DESC").fetchall()[KEEP_OPERATIONS:]
            keys = [row["id"] for row in rows if row["state"] in FINISHED - {"MANUAL_INTERVENTION"}]
            for key in keys:
                db.execute("DELETE FROM operations WHERE id=?", (key,))
                db.execute("DELETE FROM events WHERE operation=?", (key,))
        return keys
