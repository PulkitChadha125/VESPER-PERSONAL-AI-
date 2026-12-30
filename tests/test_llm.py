import asyncio

import httpx
import pytest

from vesper.config import ModelConfig
from vesper.llm import LLMError, OllamaClient, estimate_tokens, strip_thinking, trim_messages

from .conftest import FakeWeb

MODEL = ModelConfig(name="m", context=4096, timeout_seconds=300)
ASK = [{"role": "user", "content": "hi"}]


@pytest.fixture
async def web():
    return FakeWeb()


@pytest.fixture
async def llm(web):
    async with httpx.AsyncClient(transport=httpx.MockTransport(web)) as http:
        yield OllamaClient("http://ollama", http)


async def test_request_sets_context_and_disables_thinking(llm, web):
    assert await llm.chat(MODEL, ASK) == "answer"
    request = web.requests[0]
    assert request["options"]["num_ctx"] == 4096
    assert request["think"] is False
    assert request["stream"] is False


async def test_only_one_request_at_a_time(llm, web):
    await asyncio.gather(*(llm.chat(MODEL, ASK) for _ in range(5)))
    assert len(web.requests) == 5
    assert web.most_active == 1


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (httpx.ConnectError("x"), "offline"),
        (httpx.ConnectTimeout("x"), "offline"),
        (httpx.ReadTimeout("x"), "longer than 300 seconds"),
        (httpx.RemoteProtocolError("x"), "connection to Ollama was lost"),
        (httpx.Response(404, json={"error": "x"}), "ollama pull m"),
        (httpx.Response(500, text="boom"), "HTTP 500"),
        (httpx.Response(200, text="not json"), "could not read"),
        (httpx.Response(200, json={"message": None}), "could not read"),
        (httpx.Response(200, json=[]), "could not read"),
        ("", "empty reply"),
        ("<think>only thoughts", "empty reply"),
    ],
)
async def test_errors_are_clear_and_release_the_lock(llm, web, reply, expected):
    web.replies = [reply]
    with pytest.raises(LLMError, match=expected):
        await llm.chat(MODEL, ASK)
    assert await llm.chat(MODEL, ASK) == "answer"


async def test_total_timeout(llm, web):
    web.gate = asyncio.Event()
    with pytest.raises(LLMError, match="longer than 0.05 seconds"):
        await llm.chat(ModelConfig(name="m", timeout_seconds=0.05), ASK)


async def test_cut_off_reply_is_marked(llm, web):
    body = {"message": {"content": "part"}, "done_reason": "length"}
    web.replies = [httpx.Response(200, json=body)]
    assert "cut off" in await llm.chat(MODEL, ASK)


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("<think>secret</think>Hello", "Hello"),
        ("secret</think>\nHello", "Hello"),
        ("Hello<think>secret", "Hello"),
        ("Hello", "Hello"),
    ],
)
def test_strip_thinking(raw, clean):
    assert strip_thinking(raw) == clean


def test_trim_keeps_system_newest_and_recent():
    history = []
    for n in range(20):
        history += [
            {"role": "user", "content": f"q{n} " + "x" * 600},
            {"role": "assistant", "content": f"a{n} " + "y" * 600},
        ]
    result = trim_messages("sys", history, "newest", 4096)
    assert result[0] == {"role": "system", "content": "sys"}
    assert result[-1] == {"role": "user", "content": "newest"}
    assert result[1]["role"] == "user"
    assert result[-2] == history[-1]
    assert 3 < len(result) < 42
    assert sum(estimate_tokens(m["content"]) for m in result) <= 4096 - 1024


def test_trim_keeps_newest_even_when_too_long():
    result = trim_messages("sys", [{"role": "user", "content": "old"}], "z" * 50_000, 4096)
    assert [m["role"] for m in result] == ["system", "user"]
