import asyncio

import httpx
import pytest

from vesper.config import WebConfig
from vesper.web import SESSION_SECONDS, ApiError, Sessions, WebServer

PASSWORD = "correct horse battery"


@pytest.fixture
async def web(v):
    server = WebServer(
        WebConfig(port=1), PASSWORD, "secret", v.bot._assistant, v.scheduler, lambda: v.usage
    )
    server._config.port = 0  # any free port
    server.start()
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{server.port}", headers={"X-Vesper": "1"}, trust_env=False
    ) as client:
        client.v = v
        client.sessions = server.sessions
        yield client
    await asyncio.to_thread(server.stop)


@pytest.fixture
async def owner(web):
    assert (await web.post("/api/login", json={"password": PASSWORD})).status_code == 200
    return web


async def test_everything_needs_a_login(web):
    assert (await web.get("/api/state")).status_code == 401
    for path in ("chat", "clear", "model", "remind", "decide", "cancel", "run"):
        assert (await web.post(f"/api/{path}", json={"text": "x"})).status_code == 401
    web.cookies.set("vesper_session", "9999999999.forged")
    assert (await web.get("/api/state")).status_code == 401
    assert web.v.web.requests == []


async def test_requests_from_other_sites_are_refused(owner):
    reply = await owner.post("/api/clear", json={}, headers={"X-Vesper": ""})
    assert reply.status_code == 403


async def test_login_cookie_and_lockout(web):
    good = await web.post("/api/login", json={"password": PASSWORD})
    cookie = good.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    for _ in range(5):
        assert (await web.post("/api/login", json={"password": "wrong"})).status_code == 403
    assert (await web.post("/api/login", json={"password": PASSWORD})).status_code == 429


def test_sessions_expire_and_end_with_a_new_password():
    now = [1000.0]
    sessions = Sessions(PASSWORD, "s", lambda: now[0])
    token = sessions.login(PASSWORD)
    assert sessions.valid(token)
    assert not Sessions("another password", "s", lambda: now[0]).valid(token)
    assert not sessions.valid("")
    now[0] += SESSION_SECONDS + 1
    assert not sessions.valid(token)
    with pytest.raises(ApiError):
        sessions.login("é")


async def test_static_files_and_unknown_paths(web):
    page = await web.get("/")
    assert "Vesper" in page.text and "default-src 'self'" in page.headers["content-security-policy"]
    for path in ("/app.css", "/app.js", "/icon.svg", "/font.woff2"):
        assert (await web.get(path)).status_code == 200
    for path in ("/../config.py", "/.env", "/static/app.js", "/api/nothing"):
        assert (await web.get(path)).status_code == 404


async def test_chat_shares_history_and_model_with_telegram(owner):
    v = owner.v
    await v.say("from telegram")
    await owner.post("/api/model", json={"model": "fast"})
    assert (await owner.post("/api/chat", json={"text": "from web"})).json() == {"answer": "answer"}
    assert v.web.requests[-1]["model"] == "qwen3.5:2b-q4_K_M"
    assert v.web.requests[-1]["messages"][1]["content"] == "from telegram"
    assert "fast" in (await v.say("/model"))[0]
    state = (await owner.get("/api/state")).json()
    assert [m["model"] for m in state["messages"]] == ["smart", "smart", "fast", "fast"]
    assert state["model"] == "fast" and state["disk"] == 40
    await owner.post("/api/clear", json={})
    assert v.storage.history(10) == []


async def test_model_errors_are_readable(owner):
    owner.v.web.replies = [httpx.ConnectError("x")]
    reply = await owner.post("/api/chat", json={"text": "hi"})
    assert reply.status_code == 422 and "offline" in reply.json()["error"]


async def test_reminders(owner):
    v = owner.v
    assert (await owner.post("/api/remind", json={"when": "30m", "text": "a"})).status_code == 200
    bad = await owner.post("/api/remind", json={"when": "soon", "text": "a"})
    assert bad.status_code == 422
    v.web.replies = ['{"action": "create_reminder", "text": "call", "hour": 6}']
    proposal = (await owner.post("/api/chat", json={"text": "remind me at 6"})).json()["proposal"]
    assert len(proposal["options"]) == 2
    body = {"key": proposal["key"], "choice": 1}
    assert (await owner.post("/api/decide", json=body)).json() == {"saved": True}
    assert (await owner.post("/api/decide", json=body)).status_code == 422
    assert len(v.storage.pending_reminders()) == 2
    assert (await owner.post("/api/cancel", json={"id": 1})).status_code == 200
    assert (await owner.post("/api/cancel", json={"id": 1})).status_code == 404


async def test_run_task(owner):
    assert (await owner.post("/api/run", json={"task": "health"})).status_code == 200
    await owner.v.until(lambda: any("Disk: 40%" in text for text in owner.v.telegram.sent))
    assert (await owner.post("/api/run", json={"task": "rm"})).status_code == 404


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("chat", {"text": ""}),
        ("chat", {"text": 5}),
        ("chat", {"text": "x" * 9000}),
        ("model", {"model": "gpt"}),
        ("cancel", {"id": "1"}),
        ("cancel", {"id": True}),
        ("decide", {"key": "a", "choice": "0"}),
    ],
)
async def test_bad_input(owner, path, body):
    assert (await owner.post(f"/api/{path}", json=body)).status_code == 400


async def test_bad_bodies(owner):
    for content in (b"not json", b"[]", b"x" * 70_000):
        assert (await owner.post("/api/chat", content=content)).status_code == 400


async def test_search_button(owner):
    web = owner.v.web
    web.results = [{"url": "https://a.example/", "title": "A", "content": "Text"}]
    reply = await owner.post("/api/chat", json={"text": "tigers", "search": True})
    assert "https://a.example/" in reply.json()["answer"]
    assert web.searches == ["tigers"]
    web.results = []
    reply = await owner.post("/api/chat", json={"text": "tigers", "search": True})
    assert reply.status_code == 422 and "found nothing" in reply.json()["error"]
