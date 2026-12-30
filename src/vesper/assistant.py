"""What Vesper can do, shared by Telegram and the web page.

Both use the same chat history, model choice and reminders. Everything here runs on the bot's
event loop.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from .config import AppConfig
from .internet import Internet, InternetError, as_prompt, wants_internet, with_sources
from .llm import REPLY_TOKENS, OllamaClient, estimate_tokens, trim_messages
from .router import ModelRouter
from .storage import Storage
from .tasks.reminders import (
    ReminderError,
    due_options,
    looks_like_reminder,
    parse_remind,
    read_request,
)

MAX_PENDING = 20

SYSTEM_PROMPT = (
    "You are Vesper, a private personal assistant. "
    "Answer clearly and briefly in plain text, without Markdown tables or headings. "
    "You cannot run commands, set reminders or change anything yourself. "
    "If you do not know something, say so."
)
OFFLINE_PROMPT = " You have no live information here. If it is needed, suggest sending /web."
ONLINE_PROMPT = (
    " Answer from the web text in the message, and mark facts with its number, such as [1]. "
    "If the web text does not contain the answer, say that."
)


@dataclass(frozen=True)
class Proposal:
    """A plain-language reminder waiting for the owner to confirm it."""

    key: str
    text: str
    options: list[datetime]  # two options mean the owner must choose between am and pm


@dataclass(frozen=True)
class SavedReminder:
    id: int
    text: str
    due_at: datetime


class Assistant:
    def __init__(
        self,
        config: AppConfig,
        storage: Storage,
        router: ModelRouter,
        llm: OllamaClient,
        internet: Internet,
        now: Callable[[], datetime],
    ):
        self.config = config
        self.storage = storage
        self.router = router
        self.llm = llm
        self.internet = internet
        self.now = now
        self._chat_lock = asyncio.Lock()  # keeps questions and history in order
        self._history_version = 0
        self._proposals: dict[str, Proposal] = {}

    async def respond(self, text: str, search: bool = False) -> str | Proposal:
        """Answer ordinary text: a chat reply, or a reminder to confirm.

        Raises LLMError, ReminderError or InternetError with a message for the owner.
        """
        if search:
            return await self.chat(text, search=True)
        if looks_like_reminder(text):
            proposal = await self._propose(text)
            if proposal:
                return proposal
        return await self.chat(text)

    async def chat(self, question: str, key: str | None = None, search: bool = False) -> str:
        async with self._chat_lock:
            key = key or self.router.current
            model = self.router.model(key)
            version = self._history_version
            history = self.storage.history(self.config.chat.history_messages)
            local = self.now().astimezone(self.config.tz)
            system = f"{SYSTEM_PROMPT} It is {local:%A %d %B %Y, %H:%M}."
            sources, note = [], ""
            if search or (self.internet.automatic and wants_internet(question)):
                room = model.context - REPLY_TOKENS - estimate_tokens(system + question)
                try:
                    # Two thirds of the free space, so that some history still fits.
                    sources = await self.internet.research(question, max(room, 500) * 2)
                except InternetError as exc:
                    if search:
                        raise
                    note = f"\n\n(Answered without the web: {exc})"
            system += ONLINE_PROMPT if sources else OFFLINE_PROMPT
            newest = as_prompt(question, sources) if sources else question
            messages = trim_messages(system, history, newest, model.context)
            answer = await self.llm.chat(model, messages)
            answer = with_sources(answer, sources) if sources else answer + note
            # If the history was cleared while the model was working, do not bring it back.
            if version == self._history_version:
                self.storage.add_exchange(question, answer, key, self.now())
            return answer

    def clear(self) -> None:
        self._history_version += 1
        self.storage.clear_history()

    # Reminders

    def remind(self, args: str) -> SavedReminder:
        due, text = parse_remind(args, self.now(), self.config.tz)
        return self._save(text, due)

    async def _propose(self, message: str) -> Proposal | None:
        now = self.now()
        model = self.router.model(self.config.chat.reminder_model)
        request = await read_request(self.llm, model, message)
        if request.action == "none":
            return None
        options = due_options(request, message, now, self.config.tz)
        proposal = Proposal(secrets.token_hex(4), request.text.strip(), options)
        while len(self._proposals) >= MAX_PENDING:
            self._proposals.pop(next(iter(self._proposals)))
        self._proposals[proposal.key] = proposal
        return proposal

    def decide(self, key: str, choice: int | None) -> SavedReminder | None:
        """Confirm one option, or decline with None. Works once for each proposal."""
        # Removing it first means a double tap cannot create two reminders.
        proposal = self._proposals.pop(key, None)
        if proposal is None:
            raise ReminderError("That request has expired. Please send it again.")
        if choice is None:
            return None
        if not 0 <= choice < len(proposal.options):
            raise ReminderError("That is not one of the choices. Please send it again.")
        due = proposal.options[choice]
        if due < self.now():
            raise ReminderError("That time has already passed, so nothing was saved.")
        return self._save(proposal.text, due)

    def _save(self, text: str, due: datetime) -> SavedReminder:
        return SavedReminder(self.storage.add_reminder(text, due, self.now()), text, due)
