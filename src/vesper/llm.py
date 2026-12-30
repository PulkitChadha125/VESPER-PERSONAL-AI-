"""Ollama client. Only one model request runs at a time."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx

from .config import ModelConfig

# Part of the context is kept free for the reply, because the context limit covers both.
REPLY_TOKENS = 1024

Message = dict[str, str]


class LLMError(Exception):
    """A model request failed. The message is short and safe to show to the owner."""


def estimate_tokens(text: str) -> int:
    """A cautious guess: 3 bytes per token covers English and Hindi without a tokenizer."""
    return len(text.encode("utf-8", "replace")) // 3 + 5


def trim_messages(system: str, history: list[Message], newest: str, context: int) -> list[Message]:
    """Drop the oldest history until everything fits. Always keep the system prompt and newest."""
    budget = context - REPLY_TOKENS - estimate_tokens(system) - estimate_tokens(newest)
    kept: list[Message] = []
    for message in reversed(history):
        budget -= estimate_tokens(message["content"])
        if budget < 0:
            break
        kept.insert(0, message)
    while kept and kept[0]["role"] != "user":
        kept.pop(0)
    return [
        {"role": "system", "content": system},
        *kept,
        {"role": "user", "content": newest},
    ]


def strip_thinking(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    # The opening tag can be part of the prompt template, leaving only the closing one.
    text = text.rsplit("</think>", 1)[-1]
    # An unclosed block means the reply ended while still thinking.
    return text.split("<think>", 1)[0].strip()


class OllamaClient:
    def __init__(self, base_url: str, http: httpx.AsyncClient):
        self._base = base_url
        self._http = http
        self._lock = asyncio.Lock()

    async def chat(
        self, model: ModelConfig, messages: list[Message], schema: dict[str, Any] | None = None
    ) -> str:
        payload: dict[str, Any] = {
            "model": model.name,
            "messages": messages,
            "stream": False,
            "think": False,
            "options": {"num_ctx": model.context, "num_predict": REPLY_TOKENS},
        }
        if schema is not None:
            payload["format"] = schema
            payload["options"]["temperature"] = 0

        async with self._lock:
            try:
                # Waiting for the lock does not count towards the timeout.
                async with asyncio.timeout(model.timeout_seconds):
                    response = await self._http.post(
                        f"{self._base}/api/chat",
                        json=payload,
                        timeout=httpx.Timeout(model.timeout_seconds, connect=5),
                    )
            except (httpx.ConnectError, httpx.ConnectTimeout):
                raise LLMError("Ollama is offline. Check that it is running.") from None
            except (httpx.TimeoutException, TimeoutError):
                raise LLMError(
                    f"The model took longer than {model.timeout_seconds:g} seconds, so I stopped."
                ) from None
            except httpx.HTTPError:
                raise LLMError("The connection to Ollama was lost. Please try again.") from None

        if response.status_code == 404:
            raise LLMError(f"Model {model.name} is not installed. Run: ollama pull {model.name}")
        if response.status_code != 200:
            raise LLMError(f"Ollama returned an error (HTTP {response.status_code}).")
        try:
            data = response.json()
            content = data["message"]["content"]
            if not isinstance(content, str):
                raise TypeError
        except (ValueError, KeyError, TypeError):
            raise LLMError("Ollama sent a reply I could not read.") from None

        answer = strip_thinking(content)
        if not answer:
            raise LLMError("The model sent an empty reply. Please try again.")
        if schema is None and data.get("done_reason") == "length":
            answer += "\n\n(Reply cut off at the length limit.)"
        return answer

    async def installed_models(self) -> list[str] | None:
        """Installed model names, or None if Ollama cannot be reached."""
        try:
            response = await self._http.get(f"{self._base}/api/tags", timeout=5)
            response.raise_for_status()
            return [str(m["name"]) for m in response.json()["models"]]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return None
