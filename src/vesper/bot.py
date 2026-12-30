"""Telegram handlers and the owner check."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Update,
)
from telegram.constants import ChatAction, ChatType
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from .assistant import Assistant, Proposal, SavedReminder
from .internet import InternetError
from .llm import LLMError
from .scheduler import Scheduler
from .tasks.health import Usage
from .tasks.reminders import ReminderError, format_time

log = logging.getLogger(__name__)

MESSAGE_LIMIT = 4096
TYPING_SECONDS = 4  # Telegram hides the indicator after about 5 seconds

COMMANDS = [
    ("start", "Show the commands"),
    ("help", "Show the commands"),
    ("web", "Search the web, for example /web weather in Delhi"),
    ("model", "Show the current model"),
    ("clear", "Clear chat history"),
    ("status", "Show Ollama, memory, disk and uptime"),
    ("tasks", "List tasks, next run and last result"),
    ("run", "Run a task now, for example /run news"),
    ("remind", "Set a reminder, for example /remind 30m call client"),
    ("reminders", "List reminders"),
    ("cancel", "Cancel a reminder, for example /cancel 3"),
]

Context = ContextTypes.DEFAULT_TYPE


def _units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def split_message(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    """Split at a line break or space where possible. Telegram counts UTF-16 units."""
    parts = []
    while _units(text) > limit:
        end = used = 0
        for char in text:
            used += 2 if ord(char) > 0xFFFF else 1
            if used > limit:
                break
            end += 1
        cut = text.rfind("\n", end // 2, end)
        if cut < 0:
            cut = text.rfind(" ", end // 2, end)
        if cut < 0:
            cut = end
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    parts.append(text)
    return [part for part in parts if part.strip()]


def format_duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    return (f"{days}d " if days else "") + (f"{hours}h " if hours or days else "") + f"{minutes}m"


class VesperBot:
    def __init__(self, owner_id: int, assistant: Assistant, usage: Callable[[], Usage]):
        self._owner_id = owner_id
        self._assistant = assistant
        self._config = assistant.config
        self._storage = assistant.storage
        self._router = assistant.router
        self._now = assistant.now
        self._usage = usage
        self._started = time.monotonic()
        self._commands = [
            *COMMANDS[:2],
            *(
                (key, self._router.model(key).description or f"Use {self._router.model(key).name}")
                for key in self._router.names
            ),
            *COMMANDS[2:],
        ]
        self._app: Application | None = None
        self.scheduler: Scheduler | None = None

    def register(self, app: Application) -> None:
        self._app = app
        # Runs before everything else, so new handlers are protected automatically.
        app.add_handler(TypeHandler(Update, self._owner_only), group=-1)

        new = filters.UpdateType.MESSAGE  # ignore edits of old messages
        for names, handler, block in [
            (["start", "help"], self._help, True),
            # Handlers that wait for a model must not hold up other commands.
            (self._router.names, self._use_model, False),
            ("web", self._web, False),
            ("model", self._model, True),
            ("clear", self._clear, True),
            ("status", self._status, False),
            ("tasks", self._tasks, True),
            ("run", self._run, True),
            ("remind", self._remind, True),
            ("reminders", self._reminders, True),
            ("cancel", self._cancel, True),
        ]:
            app.add_handler(CommandHandler(names, handler, filters=new, block=block))
        app.add_handler(MessageHandler(new & filters.COMMAND, self._unknown))
        app.add_handler(MessageHandler(new & filters.TEXT, self._text, block=False))
        app.add_handler(MessageHandler(new & ~filters.StatusUpdate.ALL, self._unsupported))
        app.add_handler(CallbackQueryHandler(self._button))
        app.add_error_handler(self._error)

    async def publish_commands(self) -> None:
        assert self._app
        try:
            await self._app.bot.set_my_commands(
                [BotCommand(name, text) for name, text in self._commands if name != "start"]
            )
        except TelegramError as exc:
            log.warning("Could not publish the command menu: %s", type(exc).__name__)

    async def send(self, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
        """Send plain text to the owner. All replies go through here."""
        assert self._app
        parts = split_message(text)
        for index, part in enumerate(parts, 1):
            await self._app.bot.send_message(
                self._owner_id,
                part,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                reply_markup=markup if index == len(parts) else None,
            )

    # Security

    async def _owner_only(self, update: Update, context: Context) -> None:
        user, chat = update.effective_user, update.effective_chat
        if (
            user is None
            or chat is None
            or user.id != self._owner_id
            or chat.type != ChatType.PRIVATE
        ):
            log.info("Ignored an update that is not from the owner's private chat")
            raise ApplicationHandlerStop

    async def _error(self, update: object, context: Context) -> None:
        error = context.error
        if isinstance(error, TelegramError):
            log.warning("Telegram error: %s: %s", type(error).__name__, error)
            return
        log.error("Unexpected error in a handler", exc_info=error)
        if isinstance(update, Update):
            with suppress(TelegramError):
                await self.send("Something went wrong with that. The details are in the log.")

    # Chat

    async def _text(self, update: Update, context: Context) -> None:
        await self._answer(self._assistant.respond(update.effective_message.text))

    async def _use_model(self, update: Update, context: Context) -> None:
        """/<model> switches to a model. /<model> <question> uses it for one message."""
        command = update.effective_message.text.split(maxsplit=1)[0]
        key = command[1:].split("@")[0].lower()
        question = self._args(update)
        if question:
            await self._answer(self._assistant.chat(question, key))
            return
        self._router.switch(key)
        await self.send(f"Now using {key} ({self._router.model(key).name}).")

    async def _web(self, update: Update, context: Context) -> None:
        question = self._args(update)
        if question:
            await self._answer(self._assistant.respond(question, search=True))
        else:
            await self.send("Use /web weather in Delhi, or /web summarise https://example.com")

    async def _answer(self, work: Awaitable[str | Proposal]) -> None:
        async with self._typing():
            try:
                answer = await work
            except (LLMError, ReminderError, InternetError) as exc:
                await self.send(str(exc))
                return
            if isinstance(answer, Proposal):
                await self._ask_to_confirm(answer)
            else:
                await self.send(answer)

    @asynccontextmanager
    async def _typing(self) -> AsyncIterator[None]:
        async def keep_typing() -> None:
            assert self._app
            while True:
                with suppress(TelegramError):
                    await self._app.bot.send_chat_action(self._owner_id, ChatAction.TYPING)
                await asyncio.sleep(TYPING_SECONDS)

        typing = asyncio.create_task(keep_typing())
        try:
            yield
        finally:
            typing.cancel()

    # Information

    async def _help(self, update: Update, context: Context) -> None:
        lines = [f"/{name} - {text}" for name, text in self._commands if name != "start"]
        await self.send(
            "I am Vesper. Send me a message to chat, or use a command:\n\n"
            + "\n".join(lines)
            + '\n\nYou can also write "remind me at 6 pm to call the client".'
        )

    async def _model(self, update: Update, context: Context) -> None:
        key = self._router.current
        await self.send(
            f"Current model: {key} ({self._router.model(key).name})\n"
            "Switch with: " + ", ".join(f"/{name}" for name in self._router.names)
        )

    async def _clear(self, update: Update, context: Context) -> None:
        self._assistant.clear()
        await self.send("Chat history cleared.")

    async def _status(self, update: Update, context: Context) -> None:
        installed = await self._assistant.llm.installed_models()
        if installed is None:
            lines = ["Ollama: offline"]
        else:
            lines = ["Ollama: online"]
            for key in self._router.names:
                name = self._router.model(key).name
                state = (
                    "installed" if self._router.is_installed(key, installed) else "NOT installed"
                )
                lines.append(f"  {key}: {name}, {state}")
        internet = self._assistant.internet
        if internet.enabled:
            lines.append(f"Web search: {'online' if await internet.online() else 'offline'}")
        usage = self._usage()
        lines += [
            f"Memory: {usage.memory_percent:.0f}% used",
            f"Disk: {usage.disk_percent:.0f}% used",
            f"Vesper uptime: {format_duration(time.monotonic() - self._started)}",
        ]
        await self.send("\n".join(lines))

    async def _unknown(self, update: Update, context: Context) -> None:
        await self.send("I do not know that command. Send /help for the list.")

    async def _unsupported(self, update: Update, context: Context) -> None:
        await self.send("I can only read text messages.")

    # Tasks

    async def _tasks(self, update: Update, context: Context) -> None:
        assert self.scheduler
        now, tz = self._now(), self._config.tz
        blocks = []
        for task in self.scheduler.registry:
            due = self.scheduler.next_run(task)
            last = self._storage.last_run(task.name)
            lines = [
                f"{task.name}: {task.description}",
                f"  Next: {format_time(due, now, tz) if due else 'off'}",
            ]
            if self.scheduler.is_running(task.name):
                lines.append("  Running now")
            elif last:
                when = format_time(last.started_at, now, tz)
                lines.append(f"  Last: {when}, {last.status}, {last.detail or 'no details'}")
            else:
                lines.append("  Last: never")
            blocks.append("\n".join(lines))
        await self.send("\n\n".join(blocks))

    async def _run(self, update: Update, context: Context) -> None:
        assert self.scheduler
        task = self.scheduler.registry.get(self._args(update))
        if task is None:
            await self.send("Use /run with one of: " + ", ".join(self.scheduler.registry.names))
        elif self.scheduler.run_now(task):
            await self.send(f"Running {task.name}...")
        else:
            await self.send(f"{task.name} is already running.")

    # Reminders

    async def _remind(self, update: Update, context: Context) -> None:
        try:
            await self._confirm_saved(self._assistant.remind(self._args(update)))
        except ReminderError as exc:
            await self.send(str(exc))

    async def _confirm_saved(self, reminder: SavedReminder) -> None:
        when = format_time(reminder.due_at, self._now(), self._config.tz)
        await self.send(f"Reminder {reminder.id} set for {when}: {reminder.text}")

    async def _reminders(self, update: Update, context: Context) -> None:
        now = self._now()
        lines = [
            f"{r.id}. {format_time(r.due_at, now, self._config.tz)}: {r.text}"
            for r in self._storage.pending_reminders()
        ]
        await self.send("\n".join(lines) + "\n\nUse /cancel <id>" if lines else "No reminders.")

    async def _cancel(self, update: Update, context: Context) -> None:
        arg = self._args(update)
        if not (arg.isascii() and arg.isdigit() and len(arg) < 16):
            await self.send("Use /cancel <id>. Send /reminders to see the ids.")
        elif self._storage.finish_reminder(int(arg), "cancelled"):
            await self.send(f"Reminder {arg} cancelled.")
        else:
            await self.send(f"There is no waiting reminder {arg}.")

    async def _ask_to_confirm(self, proposal: Proposal) -> None:
        now = self._now()
        times = [format_time(due, now, self._config.tz) for due in proposal.options]
        if len(times) == 1:
            question = f"Set this reminder?\n\n{proposal.text}\n{times[0]}"
            labels = ["Create"]
        else:
            question = f"Morning or evening?\n\n{proposal.text}"
            labels = times
        buttons = [
            [InlineKeyboardButton(label, callback_data=f"rem:{proposal.key}:{index}")]
            for index, label in enumerate(labels)
        ]
        buttons.append([InlineKeyboardButton("Cancel", callback_data=f"rem:{proposal.key}:x")])
        await self.send(question, InlineKeyboardMarkup(buttons))

    async def _button(self, update: Update, context: Context) -> None:
        query = update.callback_query
        with suppress(TelegramError):
            await query.answer()
            await query.edit_message_reply_markup(None)
        _, _, rest = (query.data or "").partition(":")
        key, _, choice = rest.partition(":")
        try:
            saved = self._assistant.decide(key, int(choice) if choice.isdecimal() else None)
        except ReminderError as exc:
            await self.send(str(exc))
            return
        if saved:
            await self._confirm_saved(saved)
        else:
            await self.send("Cancelled. Nothing was saved.")

    @staticmethod
    def _args(update: Update) -> str:
        """Everything after the command, with its line breaks kept."""
        parts = (update.effective_message.text or "").split(maxsplit=1)
        return parts[1].strip() if len(parts) > 1 else ""
