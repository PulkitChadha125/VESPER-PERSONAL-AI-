"""SQLite storage. All times are stored as UTC ISO strings."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    model TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    due_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sent', 'cancelled'))
);
CREATE TABLE IF NOT EXISTS task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task TEXT NOT NULL,
    run_date TEXT,              -- local date for scheduled daily runs, otherwise NULL
    started_at TEXT NOT NULL,
    status TEXT NOT NULL,       -- running, sending, ok, failed
    detail TEXT NOT NULL DEFAULT '',
    UNIQUE (task, run_date)
);
CREATE TABLE IF NOT EXISTS alerts (
    key TEXT PRIMARY KEY,       -- a row exists only while the problem is active
    last_sent TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Reminder:
    id: int
    text: str
    due_at: datetime


@dataclass(frozen=True)
class TaskRun:
    started_at: datetime
    status: str
    detail: str


def _iso(value: datetime) -> str:
    # Fixed width, so that text comparison in SQL is also time comparison.
    return value.astimezone(UTC).isoformat(timespec="microseconds")


class Storage:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.execute("PRAGMA busy_timeout = 5000")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    # Chat history

    def add_exchange(self, question: str, answer: str, model: str, now: datetime) -> None:
        """Save a question and its answer together, so history never holds half a turn."""
        with self._transaction():
            self._db.executemany(
                "INSERT INTO messages (role, content, model, created_at) VALUES (?, ?, ?, ?)",
                [("user", question, model, _iso(now)), ("assistant", answer, model, _iso(now))],
            )

    def history(self, limit: int) -> list[dict[str, str]]:
        rows = self._db.execute(
            "SELECT role, content FROM messages ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [{"role": role, "content": content} for role, content in reversed(rows)]

    def transcript(self, limit: int) -> list[dict[str, str]]:
        """Recent messages with their model and time, for display."""
        rows = self._db.execute(
            "SELECT role, content, model, created_at FROM messages ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {"role": role, "text": text, "model": model, "at": at}
            for role, text, model, at in reversed(rows)
        ]

    def clear_history(self) -> None:
        self._db.execute("DELETE FROM messages")

    # Settings

    def get_setting(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_setting(self, key: str, value: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))

    # Reminders

    def add_reminder(self, text: str, due_at: datetime, now: datetime) -> int:
        cur = self._db.execute(
            "INSERT INTO reminders (text, due_at, created_at) VALUES (?, ?, ?)",
            (text, _iso(due_at), _iso(now)),
        )
        return int(cur.lastrowid or 0)

    def pending_reminders(self, due_by: datetime | None = None) -> list[Reminder]:
        sql = "SELECT id, text, due_at FROM reminders WHERE status = 'pending'"
        args: tuple[str, ...] = ()
        if due_by is not None:
            sql += " AND due_at <= ?"
            args = (_iso(due_by),)
        rows = self._db.execute(sql + " ORDER BY due_at, id", args)
        return [Reminder(i, text, datetime.fromisoformat(due)) for i, text, due in rows]

    def finish_reminder(self, reminder_id: int, status: str) -> bool:
        """Move a pending reminder to 'sent' or 'cancelled'. False if it was not pending."""
        cur = self._db.execute(
            "UPDATE reminders SET status = ? WHERE id = ? AND status = 'pending'",
            (status, reminder_id),
        )
        return cur.rowcount == 1

    # Task runs

    def daily_done(self, task: str, day: date) -> bool:
        """True if the scheduled run for this day was sent or failed.

        'sending' counts as done: after a crash at that moment the message may already
        have arrived, and a duplicate summary is worse than a missing one. 'running' does
        not count, because nothing had been sent yet.
        """
        row = self._db.execute(
            "SELECT status FROM task_runs WHERE task = ? AND run_date = ?",
            (task, day.isoformat()),
        ).fetchone()
        return row is not None and row[0] != "running"

    def start_run(self, task: str, now: datetime, day: date | None = None) -> int:
        with self._transaction():
            if day is not None:
                self._db.execute(
                    "DELETE FROM task_runs WHERE task = ? AND run_date = ? AND status = 'running'",
                    (task, day.isoformat()),
                )
            cur = self._db.execute(
                "INSERT INTO task_runs (task, run_date, started_at, status)"
                " VALUES (?, ?, ?, 'running')",
                (task, day.isoformat() if day else None, _iso(now)),
            )
            self._db.execute(
                "DELETE FROM task_runs WHERE started_at < ?", (_iso(now - timedelta(days=30)),)
            )
        return int(cur.lastrowid or 0)

    def set_run(self, run_id: int, status: str, detail: str = "") -> None:
        self._db.execute(
            "UPDATE task_runs SET status = ?, detail = ? WHERE id = ?", (status, detail, run_id)
        )

    def last_run(self, task: str) -> TaskRun | None:
        row = self._db.execute(
            "SELECT started_at, status, detail FROM task_runs WHERE task = ?"
            " ORDER BY id DESC LIMIT 1",
            (task,),
        ).fetchone()
        return TaskRun(datetime.fromisoformat(row[0]), row[1], row[2]) if row else None

    # Alerts

    def alert_sent_at(self, key: str) -> datetime | None:
        row = self._db.execute("SELECT last_sent FROM alerts WHERE key = ?", (key,)).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def set_alert(self, key: str, now: datetime) -> None:
        self._db.execute("INSERT OR REPLACE INTO alerts VALUES (?, ?)", (key, _iso(now)))

    def clear_alert(self, key: str) -> None:
        self._db.execute("DELETE FROM alerts WHERE key = ?", (key,))

    def _transaction(self) -> _Transaction:
        return _Transaction(self._db)


class _Transaction:
    def __init__(self, db: sqlite3.Connection):
        self._db = db

    def __enter__(self) -> None:
        self._db.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type: object, *_: object) -> None:
        self._db.execute("ROLLBACK" if exc_type else "COMMIT")
