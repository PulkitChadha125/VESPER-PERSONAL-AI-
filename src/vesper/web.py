"""The web page: a small JSON API and static files, using only the standard library.

Requests are handled in threads, but all work runs on the bot's event loop, so the database and
the model lock are used exactly as they are from Telegram.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any

from .assistant import Assistant, Proposal
from .config import WebConfig
from .internet import InternetError
from .llm import LLMError
from .scheduler import Scheduler
from .tasks.health import Usage
from .tasks.reminders import ReminderError

log = logging.getLogger(__name__)

COOKIE = "vesper_session"
SESSION_SECONDS = 30 * 24 * 3600
MAX_BODY = 64_000
MAX_MESSAGE = 8000
MAX_FAILURES = 5
LOCKOUT_SECONDS = 60
TRANSCRIPT = 100

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/font.woff2": ("font.woff2", "font/woff2"),
}
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        super().__init__(message)
        self.status = status


class Sessions:
    """Password check and signed cookies. Changing the password signs everyone out."""

    def __init__(self, password: str, secret: str, clock: Callable[[], float] = time.time):
        self._password = password.encode()
        self._key = hashlib.sha256(f"vesper-web\0{secret}\0{password}".encode()).digest()
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._locked_until = 0.0

    def login(self, password: str) -> str:
        with self._lock:
            if self._clock() < self._locked_until:
                raise ApiError(
                    HTTPStatus.TOO_MANY_REQUESTS, "Too many attempts. Wait a minute and try again."
                )
            if not hmac.compare_digest(password.encode("utf-8", "replace"), self._password):
                self._failures += 1
                if self._failures >= MAX_FAILURES:
                    self._failures = 0
                    self._locked_until = self._clock() + LOCKOUT_SECONDS
                    log.warning("Web login locked for a minute after repeated wrong passwords")
                raise ApiError(HTTPStatus.FORBIDDEN, "That password is not right.")
            self._failures = 0
        expires = str(int(self._clock()) + SESSION_SECONDS)
        return f"{expires}.{self._sign(expires)}"

    def valid(self, token: str) -> bool:
        expires, _, signature = token.partition(".")
        good = hmac.compare_digest(signature.encode(), self._sign(expires).encode())
        return good and int(expires) > self._clock()

    def _sign(self, value: str) -> str:
        return hmac.new(self._key, value.encode(), hashlib.sha256).hexdigest()


class WebServer:
    def __init__(
        self,
        config: WebConfig,
        password: str,
        secret: str,
        assistant: Assistant,
        scheduler: Scheduler,
        usage: Callable[[], Usage],
    ):
        self._config = config
        self.sessions = Sessions(password, secret)
        self._assistant = assistant
        self._scheduler = scheduler
        self._usage = usage
        self._server: ThreadingHTTPServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.static = {
            path: (files("vesper").joinpath("static", name).read_bytes(), kind)
            for path, (name, kind) in STATIC.items()
        }
        self._routes = {
            "/api/chat": self._chat,
            "/api/clear": self._clear,
            "/api/model": self._model,
            "/api/remind": self._remind,
            "/api/decide": self._decide,
            "/api/cancel": self._cancel,
            "/api/run": self._run,
        }

    @property
    def port(self) -> int:
        assert self._server
        return self._server.server_address[1]

    def start(self) -> None:
        """Call from the event loop. A busy port must not stop the Telegram bot."""
        self._loop = asyncio.get_running_loop()
        handler = type("Handler", (_Handler,), {"web": self})
        try:
            self._server = ThreadingHTTPServer((self._config.host, self._config.port), handler)
        except OSError as exc:
            log.error("The web page could not start on port %d: %s", self._config.port, exc)
            return
        threading.Thread(
            target=self._server.serve_forever, args=(0.1,), name="web", daemon=True
        ).start()
        log.info("Web page: http://%s:%d", self._config.host, self.port)

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()

    def call(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """Run one API request on the event loop and wait for it. Called from a web thread."""
        assert self._loop
        future = asyncio.run_coroutine_threadsafe(self._dispatch(path, body), self._loop)
        return future.result()

    async def _dispatch(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        if path == "/api/state":
            return await self._state()
        try:
            return await self._routes[path](body)
        except (LLMError, ReminderError, InternetError) as exc:
            raise ApiError(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc)) from None

    # API

    async def _state(self) -> dict[str, Any]:
        a, usage = self._assistant, self._usage()
        installed = await a.llm.installed_models()
        tasks = []
        for task in self._scheduler.registry:
            last, due = a.storage.last_run(task.name), self._scheduler.next_run(task)
            tasks.append(
                {
                    "name": task.name,
                    "description": task.description,
                    "next": _iso(due),
                    "running": self._scheduler.is_running(task.name),
                    "last": last
                    and {"at": _iso(last.started_at), "status": last.status, "detail": last.detail},
                }
            )
        return {
            "timezone": a.config.timezone,
            "now": _iso(a.now()),
            "ollama": installed is not None,
            "search": a.internet.enabled,
            "model": a.router.current,
            "models": [
                {
                    "key": key,
                    "name": a.router.model(key).name,
                    "description": a.router.model(key).description,
                    "installed": installed is not None and a.router.is_installed(key, installed),
                }
                for key in a.router.names
            ],
            "messages": a.storage.transcript(TRANSCRIPT),
            "reminders": [
                {"id": r.id, "text": r.text, "due": _iso(r.due_at)}
                for r in a.storage.pending_reminders()
            ],
            "tasks": tasks,
            "memory": round(usage.memory_percent),
            "disk": round(usage.disk_percent),
        }

    async def _chat(self, body: dict[str, Any]) -> dict[str, Any]:
        text = _text(body, "text", MAX_MESSAGE)
        answer = await self._assistant.respond(text, search=body.get("search") is True)
        if isinstance(answer, Proposal):
            options = [_iso(due) for due in answer.options]
            return {"proposal": {"key": answer.key, "text": answer.text, "options": options}}
        return {"answer": answer}

    async def _clear(self, body: dict[str, Any]) -> dict[str, Any]:
        self._assistant.clear()
        return {}

    async def _model(self, body: dict[str, Any]) -> dict[str, Any]:
        key = _text(body, "model", 40)
        if key not in self._assistant.router.names:
            raise ApiError(HTTPStatus.BAD_REQUEST, "That model is not in config.yaml.")
        self._assistant.router.switch(key)
        return {}

    async def _remind(self, body: dict[str, Any]) -> dict[str, Any]:
        saved = self._assistant.remind(f"{_text(body, 'when', 40)} {_text(body, 'text', 600)}")
        return {"id": saved.id}

    async def _decide(self, body: dict[str, Any]) -> dict[str, Any]:
        choice = body.get("choice")
        if choice is not None and type(choice) is not int:
            raise ApiError(HTTPStatus.BAD_REQUEST, "choice must be a number or null.")
        saved = self._assistant.decide(_text(body, "key", 40), choice)
        return {"saved": saved is not None}

    async def _cancel(self, body: dict[str, Any]) -> dict[str, Any]:
        reminder_id = body.get("id")
        if type(reminder_id) is not int or not 0 < reminder_id < 2**63:
            raise ApiError(HTTPStatus.BAD_REQUEST, "id must be a number.")
        if not self._assistant.storage.finish_reminder(reminder_id, "cancelled"):
            raise ApiError(HTTPStatus.NOT_FOUND, "That reminder is no longer waiting.")
        return {}

    async def _run(self, body: dict[str, Any]) -> dict[str, Any]:
        task = self._scheduler.registry.get(_text(body, "task", 40))
        if task is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "There is no such task.")
        if not self._scheduler.run_now(task):
            raise ApiError(HTTPStatus.CONFLICT, f"{task.name} is already running.")
        return {}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _text(body: dict[str, Any], key: str, limit: int) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{key} is missing.")
    if len(value) > limit:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{key} is too long (limit {limit} characters).")
    return value.strip()


class _Handler(BaseHTTPRequestHandler):
    web: WebServer
    server_version = "Vesper"
    sys_version = ""
    timeout = 30  # for slow or silent clients, not for waiting on the model

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path in self.web.static:
            content, kind = self.web.static[path]
            self._send(HTTPStatus.OK, content, kind)
        elif path == "/api/state":
            self._api(path)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

    def do_POST(self) -> None:
        path = self.path
        if path in self.web._routes or path in ("/api/login", "/api/logout"):
            self._api(path)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

    def _api(self, path: str) -> None:
        cookie = None
        try:
            # Other websites cannot send this header without permission, which we never give.
            if self.headers.get("X-Vesper") != "1":
                raise ApiError(HTTPStatus.FORBIDDEN, "Missing header.")
            body = self._body() if self.command == "POST" else {}
            if path == "/api/login":
                cookie = self._cookie(self.web.sessions.login(_text(body, "password", 500)))
                result: dict[str, Any] = {}
            elif path == "/api/logout":
                cookie, result = self._cookie("", 0), {}
            elif not self._signed_in():
                raise ApiError(HTTPStatus.UNAUTHORIZED, "Please sign in.")
            else:
                result = self.web.call(path, body)
        except ApiError as exc:
            self._json(exc.status, {"error": str(exc)})
        except Exception:
            log.exception("Web request %s failed", path)
            self._json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "Something went wrong. The details are in the log."},
            )
        else:
            self._json(HTTPStatus.OK, result, cookie)

    def _body(self) -> dict[str, Any]:
        length = self.headers.get("Content-Length", "")
        if not (length.isascii() and length.isdigit()) or int(length) > MAX_BODY:
            self.close_connection = True
            if length.isascii() and length.isdigit():
                # Read a little of it, or the browser sees a reset instead of the message.
                self.rfile.read(min(int(length), 1_000_000))
            raise ApiError(HTTPStatus.BAD_REQUEST, "The request is too large or has no length.")
        try:
            body = json.loads(self.rfile.read(int(length)))
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "The request is not valid JSON.")
        return body

    def _signed_in(self) -> bool:
        try:
            morsel = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
        except CookieError:
            return False
        return morsel is not None and self.web.sessions.valid(morsel.value)

    def _cookie(self, value: str, max_age: int = SESSION_SECONDS) -> str:
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        return f"{COOKIE}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Strict{secure}"

    def _json(self, status: HTTPStatus, body: dict[str, Any], cookie: str | None = None) -> None:
        self._send(status, json.dumps(body).encode(), "application/json", cookie)

    def _send(
        self, status: HTTPStatus, content: bytes, kind: str, cookie: str | None = None
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store" if "json" in kind else "no-cache")
            for name, value in HEADERS.items():
                self.send_header(name, value)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(content)
        except OSError:
            self.close_connection = True  # the browser went away

    def log_message(self, format: str, *args: Any) -> None:
        pass  # no access log: it adds nothing for one user
