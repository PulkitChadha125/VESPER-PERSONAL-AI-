import asyncio

import httpx
import pytest

from vesper.bot import _units, split_message

from .conftest import OWNER

GROUP = {"id": -5, "type": "group", "title": "G"}


# Owner check


@pytest.mark.parametrize("text", ["hello", "/status", "/run news", "/remind 5m x", "/clear"])
async def test_strangers_and_groups_get_no_reply(v, text):
    await v.say("hi")
    calls = len(v.telegram.calls)
    await v.say(text, 0, user=999)
    await v.say(text, 0, chat=GROUP)
    await v.say(text, 0, user=999, chat=GROUP)
    await asyncio.sleep(0.02)
    assert len(v.telegram.calls) == calls
    assert len(v.web.requests) == 1
    assert len(v.storage.history(10)) == 2
    assert v.storage.pending_reminders() == []


async def test_updates_without_a_user_are_ignored(v):
    post = {"message_id": 1, "date": 1, "chat": {"id": -9, "type": "channel"}, "text": "/status"}
    await v.push({"channel_post": post})
    assert v.telegram.sent == []


async def test_edited_messages_do_not_run_again(v):
    await v.say("hello", 0, key="edited_message")
    await v.say("/remind 5m x", 0, key="edited_message")
    await asyncio.sleep(0.02)
    assert v.telegram.sent == []
    assert v.web.requests == []


# Chat and models


async def test_chat_uses_history_and_shows_typing(v):
    v.web.replies = ["first", "second"]
    assert await v.say("one") == ["first"]
    assert await v.say("two") == ["second"]
    sent = v.web.requests[1]["messages"]
    assert [m["content"] for m in sent[1:]] == ["one", "first", "two"]
    assert "sendChatAction" in [name for name, _ in v.telegram.calls]


async def test_model_switch_survives_restart(v):
    assert "smart" in (await v.say("/model"))[0]
    await v.say("/fast")
    await v.restart()
    assert "fast" in (await v.say("/model"))[0]
    await v.say("hello")
    assert v.web.requests[-1]["model"] == "qwen3.5:2b-q4_K_M"


async def test_one_message_model(v):
    await v.say("/fast what is\ntwo plus two?")
    assert v.web.requests[0]["model"] == "qwen3.5:2b-q4_K_M"
    assert v.web.requests[0]["messages"][-1]["content"] == "what is\ntwo plus two?"
    await v.say("hello")
    assert v.web.requests[1]["model"] == "qwen3.5:4b"


async def test_ollama_offline_then_back(v):
    v.web.replies = [httpx.ConnectError("x")]
    assert "offline" in (await v.say("one"))[0]
    assert v.storage.history(10) == []
    assert await v.say("two") == ["answer"]


async def test_commands_work_while_the_model_is_busy(v):
    v.web.gate = asyncio.Event()
    await v.say("slow question", 0)
    await v.until(lambda: v.web.active == 1)
    assert "smart" in (await v.say("/model"))[0]
    v.web.gate.set()
    await v.until(lambda: v.telegram.sent[-1] == "answer")


async def test_two_quick_messages_stay_in_order(v):
    v.web.gate = asyncio.Event()
    v.web.replies = ["first", "second"]
    await v.say("one", 0)
    await v.say("two", 0)
    v.web.gate.set()
    await v.until(lambda: len(v.telegram.sent) == 2)
    assert v.telegram.sent == ["first", "second"]
    assert v.web.requests[1]["messages"][-2]["content"] == "first"
    assert v.web.most_active == 1


async def test_clear(v):
    await v.say("one")
    await v.say("/clear")
    assert v.storage.history(10) == []


async def test_clear_during_a_reply_stays_cleared(v):
    v.web.gate = asyncio.Event()
    await v.say("one", 0)
    await v.until(lambda: v.web.active == 1)
    await v.say("/clear")
    v.web.gate.set()
    await v.until(lambda: v.telegram.sent[-1] == "answer")
    assert v.storage.history(10) == []


async def test_long_reply_is_split(v):
    v.web.replies = ["word " * 2000]
    parts = await v.say("one", 3)
    assert all(len(p) <= 4096 for p in parts)


async def test_help_status_and_unknown(v):
    help_text = (await v.say("/help"))[0]
    for name in ("smart", "fast", "clear", "status", "tasks", "run", "remind", "cancel"):
        assert f"/{name}" in help_text
    v.web.models = ["qwen3.5:4b"]
    status = (await v.say("/status"))[0]
    assert "qwen3.5:4b, installed" in status
    assert "2b-q4_K_M, NOT installed" in status
    assert "Memory: 50%" in status
    assert "do not know" in (await v.say("/nonsense"))[0]


async def test_photo_gets_a_text_only_reply(v):
    user = {"id": OWNER, "is_bot": False, "first_name": "U"}
    photo = [{"file_id": "a", "file_unique_id": "b", "width": 1, "height": 1}]
    chat = {"id": OWNER, "type": "private"}
    await v.push(
        {"message": {"message_id": 1, "date": 1, "chat": chat, "from": user, "photo": photo}}
    )
    assert "only read text" in v.telegram.sent[-1]


# Splitting


def test_split_prefers_line_breaks():
    text = "a" * 60 + "\n" + "b" * 60
    assert split_message(text, 100) == ["a" * 60, "b" * 60]


@pytest.mark.parametrize("text", ["x" * 1000, "🙂" * 500, "नमस्ते " * 200, "a b\n" * 300])
def test_split_loses_nothing_and_respects_the_limit(text):
    parts = split_message(text, 100)
    assert all(0 < _units(p) <= 100 for p in parts)
    assert "".join("".join(parts).split()) == "".join(text.split())


def test_split_short_and_blank():
    assert split_message("hi") == ["hi"]
    assert split_message("  ") == []


# Extra models


async def test_a_new_model_only_needs_config(make):
    models = {
        "smart": {"name": "qwen3.5:4b"},
        "fast": {"name": "qwen3.5:2b-q4_K_M"},
        "coder": {"name": "coder-model", "description": "For programming questions"},
    }
    h = await make({"models": models})
    assert "/coder - For programming questions" in (await h.say("/help"))[0]
    await h.say("/coder fix this")
    assert h.web.requests[-1]["model"] == "coder-model"
    assert "Now using coder" in (await h.say("/coder"))[0]
    h.web.models.append("coder-model:latest")
    assert "coder: coder-model, installed" in (await h.say("/status"))[0]

    # Removing the selected model from config.yaml falls back to the default.
    del h.raw["models"]["coder"]
    await h.restart()
    assert "Current model: smart" in (await h.say("/model"))[0]
