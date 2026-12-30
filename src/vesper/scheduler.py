"""Runs reminders and scheduled tasks.

A short tick compares the clock with what SQLite says is already done. There are no timers to
restore, so a restart, a crash or a sleeping laptop all recover through the same code.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from .storage import Storage
from .tasks.base import Daily, Task, TaskError, TaskRegistry
from .tasks.reminders import format_time

log = logging.getLogger(__name__)

TICK_SECONDS = 5
LATE_AFTER = timedelta(minutes=1)
RETRY_AFTER = timedelta(seconds=60)

Send = Callable[[str], Awaitable[None]]


class Scheduler:
    def __init__(
        self,
        registry: TaskRegistry,
        storage: Storage,
        send: Send,
        now: Callable[[], datetime],
        tz: ZoneInfo,
    ):
        self.registry = registry
        self._storage = storage
        self._send = send
        self._now = now
        self._tz = tz
        self._running: dict[str, asyncio.Task[None]] = {}
        self._last_start: dict[str, datetime] = {}
        self._reminder_retry: dict[int, datetime] = {}

    async def tick(self) -> None:
        for task in self.registry:
            try:
                self._start_if_due(task)
            except Exception:
                log.exception("Could not start task %s", task.name)
        await self._send_due_reminders()

    async def wait(self) -> None:
        """Wait for the tasks that are running now."""
        await asyncio.gather(*self._running.values())

    async def stop(self) -> None:
        for running in self._running.values():
            running.cancel()
        await asyncio.gather(*self._running.values(), return_exceptions=True)

    def is_running(self, name: str) -> bool:
        return name in self._running

    def run_now(self, task: Task) -> bool:
        """Start a task for /run. False if it is already running."""
        return self._start(task, manual=True)

    def next_run(self, task: Task) -> datetime | None:
        if not task.enabled:
            return None
        now = self._now()
        if isinstance(task.schedule, Daily):
            today = now.astimezone(self._tz).date()
            due = datetime.combine(today, task.schedule.at, self._tz)
            if self._storage.daily_done(task.name, today):
                due = datetime.combine(today + timedelta(days=1), task.schedule.at, self._tz)
            return max(due.astimezone(UTC), now)
        last = self._last_start.get(task.name)
        return max(last + task.schedule.interval, now) if last else now

    # Tasks

    def _start_if_due(self, task: Task) -> None:
        if not task.enabled or self.is_running(task.name):
            return
        now = self._now()
        if isinstance(task.schedule, Daily):
            local = now.astimezone(self._tz)
            if local.time() >= task.schedule.at and not self._storage.daily_done(
                task.name, local.date()
            ):
                self._start(task, manual=False)
        else:
            last = self._last_start.get(task.name)
            if last is None or now - last >= task.schedule.interval:
                self._last_start[task.name] = now
                self._start(task, manual=False)

    def _start(self, task: Task, manual: bool) -> bool:
        if self.is_running(task.name):
            return False
        running = asyncio.create_task(self._run(task, manual), name=f"task:{task.name}")
        self._running[task.name] = running
        running.add_done_callback(lambda _: self._running.pop(task.name, None))
        return True

    async def _run(self, task: Task, manual: bool) -> None:
        run_id: int | None = None
        try:
            now = self._now()
            daily = isinstance(task.schedule, Daily) and not manual
            day = now.astimezone(self._tz).date() if daily else None
            run_id = self._storage.start_run(task.name, now, day)
            result = await task.run(manual)
            if result.text:
                self._storage.set_run(run_id, "sending", result.detail)
                await self._send(result.text)
            if result.after_send:
                result.after_send()
            self._storage.set_run(run_id, "ok", result.detail)
            self._storage.clear_alert(f"task:{task.name}")
        except Exception as exc:
            reason = str(exc) if isinstance(exc, TaskError) else type(exc).__name__
            log.error("Task %s failed: %s", task.name, reason, exc_info=exc)
            try:
                if run_id is not None:
                    self._storage.set_run(run_id, "failed", reason)
                await self._report_failure(task, reason, manual)
            except Exception:
                log.exception("Could not report the failure of task %s", task.name)

    async def _report_failure(self, task: Task, reason: str, manual: bool) -> None:
        """Tell the owner once, not on every run, until the task works again."""
        key = f"task:{task.name}"
        if manual or self._storage.alert_sent_at(key) is None:
            await self._send(f"Task {task.name} failed: {reason}")
            self._storage.set_alert(key, self._now())

    # Reminders

    async def _send_due_reminders(self) -> None:
        now = self._now()
        for reminder in self._storage.pending_reminders(due_by=now):
            if self._reminder_retry.get(reminder.id, now) > now:
                continue
            text = f"Reminder: {reminder.text}"
            if now - reminder.due_at > LATE_AFTER:
                text += f"\n(Late: this was due {format_time(reminder.due_at, now, self._tz)})"
            try:
                await self._send(text)
            except Exception as exc:
                # It stays pending, so it is tried again and also survives a restart.
                log.warning("Reminder %d not sent: %s", reminder.id, type(exc).__name__)
                self._reminder_retry[reminder.id] = now + RETRY_AFTER
                continue
            self._storage.finish_reminder(reminder.id, "sent")
            self._reminder_retry.pop(reminder.id, None)
