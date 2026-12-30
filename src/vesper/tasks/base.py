"""Shared task interface and registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import time, timedelta


@dataclass(frozen=True)
class Daily:
    at: time


@dataclass(frozen=True)
class Every:
    interval: timedelta


@dataclass(frozen=True)
class TaskResult:
    detail: str  # short line for /tasks
    text: str | None = None  # message for the owner, or None to stay silent
    after_send: Callable[[], None] | None = None  # runs only if the message was delivered


class TaskError(Exception):
    """A task failed for a known reason. The message is safe to show to the owner."""


class Task(ABC):
    name: str
    description: str
    enabled: bool
    schedule: Daily | Every

    @abstractmethod
    async def run(self, manual: bool) -> TaskResult:
        """Do the work and return the message. The scheduler sends it."""


class TaskRegistry:
    """The fixed list of tasks. Nothing can be added while the bot runs."""

    def __init__(self, tasks: Iterable[Task]):
        self._tasks = {task.name: task for task in tasks}

    def __iter__(self):
        return iter(self._tasks.values())

    def get(self, name: str) -> Task | None:
        return self._tasks.get(name.lower())

    @property
    def names(self) -> list[str]:
        return list(self._tasks)
