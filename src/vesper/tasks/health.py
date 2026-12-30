"""System health: disk and memory alerts."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import psutil

from ..config import HealthConfig
from ..storage import Storage
from .base import Every, Task, TaskResult


@dataclass(frozen=True)
class Usage:
    memory_percent: float
    disk_percent: float


def read_usage(path: Path) -> Usage:
    return Usage(psutil.virtual_memory().percent, psutil.disk_usage(str(path)).percent)


class HealthTask(Task):
    name = "health"
    description = "Disk and memory check"

    def __init__(
        self,
        config: HealthConfig,
        storage: Storage,
        usage: Callable[[], Usage],
        now: Callable[[], datetime],
    ):
        self.enabled = config.enabled
        self.schedule = Every(timedelta(minutes=config.every_minutes))
        self._config = config
        self._storage = storage
        self._usage = usage
        self._now = now

    async def run(self, manual: bool) -> TaskResult:
        usage, now = self._usage(), self._now()
        checks = [
            ("Disk", usage.disk_percent, self._config.disk_alert_percent),
            ("Memory", usage.memory_percent, self._config.memory_alert_percent),
        ]
        detail = ", ".join(f"{name.lower()} {value:.0f}%" for name, value, _ in checks)
        if manual:
            lines = [
                f"{name}: {value:.0f}% used ({'HIGH' if value >= limit else 'ok'},"
                f" alert at {limit:g}%)"
                for name, value, limit in checks
            ]
            return TaskResult(detail, "\n".join(lines))

        lines, updates = [], []
        repeat = timedelta(hours=self._config.repeat_alert_hours)
        for name, value, limit in checks:
            key = f"health:{name.lower()}"
            last = self._storage.alert_sent_at(key)
            if value >= limit:
                if last is None or now - last >= repeat:
                    lines.append(f"Warning: {name.lower()} is {value:.0f}% full (limit {limit:g}%)")
                    updates.append((self._storage.set_alert, (key, now)))
            elif last is not None:
                lines.append(f"Recovered: {name.lower()} is back to {value:.0f}%")
                updates.append((self._storage.clear_alert, (key,)))

        def save() -> None:
            for update, args in updates:
                update(*args)

        return TaskResult(detail, "\n".join(lines) or None, save)
