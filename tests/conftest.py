"""Fakes for Telegram, Ollama, RSS and the clock. No test touches the network."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from telegram import Update
from telegram.ext import Application
from telegram.request import BaseRequest

from vesper.config import AppConfig, Env
from vesper.main import build
from vesper.storage import Storage
from vesper.tasks.health import Usage

OWNER = 111
TOKEN = "123456:" + "A" * 35
PUBLIC_IP = "93.184.216.34"


async def fake_resolve(host: str, port: int) -> list[str]:
    private = {
        "router.example": "192.168.1.1",
        "localhost": "127.0.0.1",
        "tail.example": "100.64.0.1",
    }
    return [private.get(host, PUBLIC_IP)]


class FakeClock:
    def __init__(self, now: datetime):
        self.value = now

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **delta: float) -> None:
        self.value += timedelta(**delta)


class FakeTelegram(BaseRequest):
    """Stands in for the Telegram servers, below the real python-telegram-bot code."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.offline = False

    @property
    def read_timeout(self):
        return 5

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **_):
        from telegram.error import NetworkError

        name = url.rsplit("/", 1)[1]
        data = request_data.parameters if request_data else {}
        if self.offline:
            raise NetworkError("offline")
        self.calls.append((name, data))
        chat = {"id": OWNER, "type": "private"}
        result: object = True
        if name == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "V", "username": "vesper_bot"}
        elif name in ("sendMessage", "editMessageReplyMarkup"):
            result = {"message_id": 1, "date": 0, "chat": chat, "text": "x"}
        return 200, json.dumps({"ok": True, "result": result}).encode()

    @property
    def sent(self) -> list[str]:
        return [data["text"] for name, data in self.calls if name == "sendMessage"]

    @property
    def buttons(self) -> list[dict]:
        """Buttons of the newest message."""
        data = [data for name, data in self.calls if name == "sendMessage"][-1]
        markup = data.get("reply_markup") or {"inline_keyboard": []}
        return [button for row in markup["inline_keyboard"] for button in row]


class FakeWeb:
    """Stands in for Ollama and for RSS feeds."""

    def __init__(self):
        self.requests: list[dict] = []
        self.replies: list[object] = []  # str, httpx.Response or Exception. Default: "answer"
        self.feeds: dict[str, object] = {}
        self.results: list[dict] | Exception = []
        self.searches: list[str] = []
        self.pages: dict[str, object] = {}  # str (HTML) or httpx.Response, by address
        self.opened: list[str] = []
        self.models = ["qwen3.5:4b", "qwen3.5:2b-q4_K_M"]
        self.active = self.most_active = 0
        self.gate: asyncio.Event | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": m} for m in self.models]})
        if request.url.port == 8888:
            if isinstance(self.results, Exception):
                raise self.results
            if request.url.path == "/search":
                self.searches.append(request.url.params["q"])
            return httpx.Response(200, json={"results": self.results})
        if request.url.host == PUBLIC_IP:
            url = f"{request.url.scheme}://{request.headers['host']}{request.url.path}"
            self.opened.append(url)
            page = self.pages.get(url, httpx.Response(404))
            return page if isinstance(page, httpx.Response) else httpx.Response(200, html=page)
        if request.url.path != "/api/chat":
            feed = self.feeds[str(request.url)]
            if isinstance(feed, Exception):
                raise feed
            return httpx.Response(200, content=feed)
        self.requests.append(json.loads(request.content))
        self.active += 1
        self.most_active = max(self.most_active, self.active)
        try:
            await (self.gate.wait() if self.gate else asyncio.sleep(0))
        finally:
            self.active -= 1
        reply = self.replies.pop(0) if self.replies else "answer"
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json={"message": {"content": reply}, "done_reason": "stop"})


class Harness:
    """The real application, with only the outside world replaced."""

    def __init__(self, path, config: dict | None = None):
        # 09:00 in India, 03:30 UTC, on a Wednesday
        self.clock = FakeClock(datetime(2027, 1, 6, 3, 30, tzinfo=UTC))
        self.path = path
        self.raw = {
            "models": {
                "smart": {"name": "qwen3.5:4b"},
                "fast": {"name": "qwen3.5:2b-q4_K_M"},
            },
            **(config or {}),
        }
        self.telegram = FakeTelegram()
        self.web = FakeWeb()
        self.usage = Usage(memory_percent=50, disk_percent=40)
        self._ids = 0

    async def start(self) -> None:
        env = Env(_env_file=None, telegram_bot_token=TOKEN, telegram_owner_id=OWNER)
        self.storage = Storage(self.path)
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.web))
        builder = (
            Application.builder()
            .token(TOKEN)
            .request(self.telegram)
            .get_updates_request(FakeTelegram())
        )
        self.app, self.bot, self.scheduler = build(
            env,
            AppConfig.model_validate(self.raw),
            self.storage,
            http,
            builder,
            now=self.clock,
            usage=lambda: self.usage,
            resolver=fake_resolve,
        )
        await self.app.initialize()
        await self.app.start()

    async def stop(self) -> None:
        await self.scheduler.stop()
        await self.app.stop()
        await self.app.shutdown()
        self.storage.close()

    async def restart(self) -> None:
        await self.stop()
        await self.start()

    async def push(self, payload: dict) -> None:
        self._ids += 1
        update = Update.de_json({"update_id": self._ids, **payload}, self.app.bot)
        await self.app.process_update(update)

    async def say(self, text: str, replies: int = 1, *, user=OWNER, chat=None, key="message"):
        """Send a message to the bot, wait for its replies and return them."""
        before = len(self.telegram.sent)
        message = {
            "message_id": 5,
            "date": 1,
            "chat": chat or {"id": user, "type": "private"},
            "from": {"id": user, "is_bot": False, "first_name": "U"},
            "text": text,
        }
        if text.startswith("/"):
            length = len(text.split()[0])
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": length}]
        await self.push({key: message})
        await self.until(lambda: len(self.telegram.sent) >= before + replies)
        return self.telegram.sent[before:]

    async def press(self, data: str, *, user=OWNER, replies: int = 1) -> list[str]:
        before = len(self.telegram.sent)
        chat = {"id": user, "type": "private"}
        await self.push(
            {
                "callback_query": {
                    "id": "1",
                    "from": {"id": user, "is_bot": False, "first_name": "U"},
                    "chat_instance": "1",
                    "message": {"message_id": 1, "date": 1, "chat": chat, "text": "x"},
                    "data": data,
                }
            }
        )
        await self.until(lambda: len(self.telegram.sent) >= before + replies)
        return self.telegram.sent[before:]

    async def tick(self) -> list[str]:
        """One scheduler tick, including the tasks it starts. Returns what was sent."""
        before = len(self.telegram.sent)
        await self.scheduler.tick()
        await self.scheduler.wait()
        return self.telegram.sent[before:]

    @staticmethod
    async def until(condition) -> None:
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(0.001)


@pytest.fixture
async def make(tmp_path):
    made: list[Harness] = []

    async def _make(config: dict | None = None) -> Harness:
        harness = Harness(tmp_path / f"{len(made)}.db", config)
        await harness.start()
        made.append(harness)
        return harness

    yield _make
    for harness in made:
        await harness.stop()


@pytest.fixture
async def v(make):
    return await make()
