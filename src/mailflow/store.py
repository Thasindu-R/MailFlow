"""SQLite persistence: processed-email tracking, run history, execution events, and a run lease.

Each email moves through stages: pending -> analyzed -> delivered -> done. A failure keeps the
stage reached so the next run resumes there: an email whose summary was already sent is never
summarized or sent again, it only gets its Gmail label applied.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .models import EmailAnalysis, EmailRecord

SCHEMA = """
CREATE TABLE IF NOT EXISTS emails (
    message_id TEXT PRIMARY KEY,
    thread_id TEXT,
    subject TEXT,
    sender TEXT,
    received_at TEXT,
    matched_rules TEXT NOT NULL DEFAULT '[]',
    priority_hint TEXT,
    stage TEXT NOT NULL DEFAULT 'pending',      -- pending | analyzed | delivered | done
    state TEXT NOT NULL DEFAULT 'active',       -- active | failed | dead
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    priority TEXT,
    analysis TEXT,
    body_truncated INTEGER NOT NULL DEFAULT 0,
    summary_message_id TEXT,
    first_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    processed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_emails_stage ON emails(stage, state);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    trigger TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',     -- running | success | partial | failed | skipped
    discovered INTEGER NOT NULL DEFAULT 0,
    processed INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    ts TEXT NOT NULL,
    level TEXT NOT NULL,
    stage TEXT,
    message_id TEXT,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id);

CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # Emails

    def _record(self, row: sqlite3.Row) -> EmailRecord:
        return EmailRecord(
            message_id=row["message_id"],
            thread_id=row["thread_id"] or "",
            subject=row["subject"] or "",
            sender=row["sender"] or "",
            received_at=row["received_at"],
            matched_rules=json.loads(row["matched_rules"]),
            priority_hint=row["priority_hint"],
            status=row["stage"] if row["state"] == "active" else f"{row['state']}:{row['stage']}",
            attempts=row["attempts"],
            analysis=EmailAnalysis.model_validate_json(row["analysis"]) if row["analysis"] else None,
            body_truncated=bool(row["body_truncated"]),
        )

    def get(self, message_id: str) -> EmailRecord | None:
        row = self.db.execute("SELECT * FROM emails WHERE message_id=?", (message_id,)).fetchone()
        return self._record(row) if row else None

    def stage(self, message_id: str) -> tuple[str, str] | None:
        row = self.db.execute("SELECT stage, state FROM emails WHERE message_id=?", (message_id,)).fetchone()
        return (row["stage"], row["state"]) if row else None

    def upsert_discovered(self, rec: EmailRecord) -> None:
        ts = now()
        existing = self.get(rec.message_id)
        if existing:
            rules = sorted(set(existing.matched_rules) | set(rec.matched_rules))
            self.db.execute(
                "UPDATE emails SET matched_rules=?, priority_hint=COALESCE(?, priority_hint), updated_at=? "
                "WHERE message_id=?",
                (json.dumps(rules), rec.priority_hint, ts, rec.message_id),
            )
            return
        self.db.execute(
            "INSERT INTO emails (message_id, thread_id, subject, sender, received_at, matched_rules, "
            "priority_hint, first_seen_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (rec.message_id, rec.thread_id, rec.subject, rec.sender, rec.received_at,
             json.dumps(sorted(rec.matched_rules)), rec.priority_hint, ts, ts),
        )

    def resumable(self, max_attempts: int, limit: int) -> list[EmailRecord]:
        """Emails seen before but not finished (failed or interrupted), oldest first."""
        rows = self.db.execute(
            "SELECT * FROM emails WHERE stage != 'done' AND state != 'dead' AND attempts < ? "
            "ORDER BY first_seen_at LIMIT ?",
            (max_attempts, limit),
        ).fetchall()
        return [self._record(r) for r in rows]

    def save_analysis(self, message_id: str, analysis: EmailAnalysis, truncated: bool) -> None:
        self.db.execute(
            "UPDATE emails SET analysis=?, priority=?, body_truncated=?, stage='analyzed', state='active', "
            "updated_at=? WHERE message_id=?",
            (analysis.model_dump_json(), analysis.priority, int(truncated), now(), message_id),
        )

    def mark_delivered(self, message_id: str, summary_message_id: str) -> None:
        self.db.execute(
            "UPDATE emails SET stage='delivered', state='active', summary_message_id=?, updated_at=? "
            "WHERE message_id=?",
            (summary_message_id, now(), message_id),
        )

    def mark_done(self, message_id: str) -> None:
        ts = now()
        self.db.execute(
            "UPDATE emails SET stage='done', state='active', last_error=NULL, updated_at=?, processed_at=? "
            "WHERE message_id=?",
            (ts, ts, message_id),
        )

    def record_failure(self, message_id: str, error: str, max_attempts: int) -> str:
        """Count a failed attempt. Returns the new state: 'failed' (will retry) or 'dead'."""
        row = self.db.execute("SELECT attempts FROM emails WHERE message_id=?", (message_id,)).fetchone()
        attempts = (row["attempts"] if row else 0) + 1
        state = "dead" if attempts >= max_attempts else "failed"
        self.db.execute(
            "UPDATE emails SET attempts=?, state=?, last_error=?, updated_at=? WHERE message_id=?",
            (attempts, state, error[:2000], now(), message_id),
        )
        return state

    def reset(self, message_id: str | None = None) -> int:
        """Make dead/failed emails eligible again (one, or all dead ones)."""
        if message_id:
            cur = self.db.execute(
                "UPDATE emails SET state='active', attempts=0, updated_at=? WHERE message_id=? AND stage!='done'",
                (now(), message_id),
            )
        else:
            cur = self.db.execute(
                "UPDATE emails SET state='active', attempts=0, updated_at=? WHERE state='dead'", (now(),)
            )
        return cur.rowcount

    def history(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT message_id, subject, sender, stage, state, attempts, priority, matched_rules, "
            "last_error, updated_at FROM emails ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def counts(self) -> dict[str, int]:
        rows = self.db.execute(
            "SELECT CASE WHEN state='active' THEN stage ELSE state END AS s, COUNT(*) AS n "
            "FROM emails GROUP BY s"
        ).fetchall()
        return {r["s"]: r["n"] for r in rows}

    # Runs and events

    def start_run(self, trigger: str) -> str:
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]
        self.db.execute("INSERT INTO runs (run_id, trigger, started_at) VALUES (?,?,?)", (run_id, trigger, now()))
        return run_id

    def finish_run(self, run_id: str, status: str, discovered: int = 0, processed: int = 0,
                   failed: int = 0, error: str | None = None) -> None:
        self.db.execute(
            "UPDATE runs SET finished_at=?, status=?, discovered=?, processed=?, failed=?, error=? WHERE run_id=?",
            (now(), status, discovered, processed, failed, error, run_id),
        )

    def runs(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def log_event(self, run_id: str | None, level: str, message: str, *, stage: str | None = None,
                  message_id: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO events (run_id, ts, level, stage, message_id, message) VALUES (?,?,?,?,?,?)",
            (run_id, now(), level, stage, message_id, message[:4000]),
        )

    def events(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM events WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        return [dict(r) for r in rows]

    # Key/value state and the single-runner lease

    def get_value(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_value(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO kv (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))

    def acquire_lease(self, owner: str, ttl_seconds: int) -> bool:
        """Only one MailFlow process may run at a time, or emails could be summarized twice."""
        expires = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat(timespec="seconds")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT value FROM kv WHERE key='lease'").fetchone()
            if row:
                holder, until = json.loads(row["value"])
                if holder != owner and until > now():
                    self.db.execute("ROLLBACK")
                    return False
            self.db.execute(
                "INSERT INTO kv (key, value) VALUES ('lease', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps([owner, expires]),),
            )
            self.db.execute("COMMIT")
            return True
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def release_lease(self, owner: str) -> None:
        row = self.db.execute("SELECT value FROM kv WHERE key='lease'").fetchone()
        if row and json.loads(row["value"])[0] == owner:
            self.db.execute("DELETE FROM kv WHERE key='lease'")
