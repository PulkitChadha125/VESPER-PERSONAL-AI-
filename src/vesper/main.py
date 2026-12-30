"""Starts Vesper: python -m vesper.main"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import sys
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
from telegram.error import InvalidToken
from telegram.ext import Application, ApplicationBuilder, ContextTypes

from .assistant import Assistant
from .bot import VesperBot
from .config import AppConfig, ConfigError, Env, load_config, load_env
from .internet import Internet, Resolver, resolve
from .llm import OllamaClient
from .router import ModelRouter
from .scheduler import TICK_SECONDS, Scheduler
from .storage import Storage
from .tasks.base import TaskRegistry
from .tasks.health import HealthTask, Usage, read_usage
from .tasks.news import NewsTask
from .web import WebServer

log = logging.getLogger("vesper")


class RedactingFormatter(logging.Formatter):
    """A second safety net: the bot token never reaches the log, even inside a traceback."""

    def __init__(self, fmt: str, secret: str):
        super().__init__(fmt)
        self._secret = secret

    def format(self, record: logging.LogRecord) -> str:
        return super().format(record).replace(self._secret, "[token]")


def setup_logging(level: str, token: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(
        RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s", token)
    )
    logging.basicConfig(level=level, handlers=[handler], force=True)
    # httpx logs full Telegram URLs, which contain the token. Telegram debug logs contain chats.
    for name in ("httpx", "httpcore", "telegram", "apscheduler"):
        logging.getLogger(name).setLevel(logging.WARNING)


def utc_now() -> datetime:
    return datetime.now(UTC)


def build(
    env: Env,
    config: AppConfig,
    storage: Storage,
    http: httpx.AsyncClient,
    builder: ApplicationBuilder | None = None,
    now: Callable[[], datetime] = utc_now,
    usage: Callable[[], Usage] | None = None,
    resolver: Resolver = resolve,
) -> tuple[Application, VesperBot, Scheduler]:
    """Connect all the parts. Tests pass fakes for the network, clock and system usage."""
    usage = usage or (lambda: read_usage(env.database_path.parent))
    router = ModelRouter(config, storage)
    llm = OllamaClient(env.ollama_base_url, http)
    registry = TaskRegistry(
        [
            NewsTask(config.tasks.news, router.model(config.tasks.news.model), llm, http, now),
            HealthTask(config.tasks.health, storage, usage, now),
        ]
    )
    assistant = Assistant(
        config, storage, router, llm, Internet(config.search, http, resolver), now
    )
    bot = VesperBot(env.telegram_owner_id, assistant, usage)
    scheduler = Scheduler(registry, storage, bot.send, now, config.tz)
    bot.scheduler = scheduler
    web: WebServer | None = None
    if config.web.enabled and env.web_password:
        secret = env.telegram_bot_token.get_secret_value()
        web = WebServer(
            config.web, env.web_password.get_secret_value(), secret, assistant, scheduler, usage
        )

    async def tick(context: ContextTypes.DEFAULT_TYPE) -> None:
        await scheduler.tick()

    async def on_start(app: Application) -> None:
        if web:
            web.start()
        elif config.web.enabled:
            log.info("The web page is off, because WEB_PASSWORD is not set in .env")
        await bot.publish_commands()
        assert app.job_queue
        app.job_queue.run_repeating(tick, interval=TICK_SECONDS, first=1)
        log.info("Vesper is running")

    async def on_stop(app: Application) -> None:
        if web:
            await asyncio.to_thread(web.stop)
        await scheduler.stop()

    async def on_shutdown(app: Application) -> None:
        await http.aclose()

    builder = builder or Application.builder().token(env.telegram_bot_token.get_secret_value())
    app = builder.post_init(on_start).post_stop(on_stop).post_shutdown(on_shutdown).build()
    bot.register(app)
    return app, bot, scheduler


def main() -> int:
    try:
        env = load_env()
        config = load_config()
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    setup_logging(env.log_level, env.telegram_bot_token.get_secret_value())
    try:
        storage = Storage(env.database_path)
    except (OSError, sqlite3.Error) as exc:
        print(f"Cannot open the database {env.database_path}: {exc}", file=sys.stderr)
        return 2

    # Ollama and feeds are reached directly, never through a system proxy.
    http = httpx.AsyncClient(trust_env=False, headers={"User-Agent": "Mozilla/5.0 (RSS reader)"})
    app, _, _ = build(env, config, storage, http)
    try:
        app.run_polling(allowed_updates=["message", "callback_query"], bootstrap_retries=-1)
    except InvalidToken:
        print("Telegram rejected TELEGRAM_BOT_TOKEN. Check it in .env.", file=sys.stderr)
        return 2
    finally:
        storage.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
