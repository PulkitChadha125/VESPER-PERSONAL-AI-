"""Loads and validates .env and config.yaml."""

from __future__ import annotations

import re
from datetime import time
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

# Each model also becomes a Telegram command, so it cannot reuse one of these names.
RESERVED_NAMES = {
    "start",
    "web",
    "help",
    "model",
    "clear",
    "status",
    "tasks",
    "run",
    "remind",
    "reminders",
    "cancel",
}


class ConfigError(Exception):
    """A setting is missing or invalid. The message is safe to print."""


class Env(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    telegram_bot_token: SecretStr
    telegram_owner_id: int = Field(gt=0)
    ollama_base_url: str = "http://127.0.0.1:11434"
    database_path: Path = Path("./data/vesper.db")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    web_password: SecretStr | None = None  # the web page stays off without it

    @field_validator("web_password")
    @classmethod
    def _password_length(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or not value.get_secret_value():
            return None
        if len(value.get_secret_value()) < 12:
            raise ValueError("must have at least 12 characters")
        return value

    @field_validator("telegram_bot_token")
    @classmethod
    def _token_format(cls, value: SecretStr) -> SecretStr:
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", value.get_secret_value()):
            raise ValueError("does not look like a BotFather token (123456:ABC...)")
        return value

    @field_validator("ollama_base_url")
    @classmethod
    def _url_format(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("must start with http:// or https://")
        return value.rstrip("/")

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value


class _Strict(BaseModel):
    # Unknown keys are almost always typos, so they are errors.
    model_config = ConfigDict(extra="forbid")


class ModelConfig(_Strict):
    name: str = Field(min_length=1)  # the name Ollama uses
    description: str = Field(default="", max_length=100)
    context: int = Field(default=4096, ge=2048)
    timeout_seconds: float = Field(default=300, gt=0)


class ChatConfig(_Strict):
    default_model: str = "smart"
    reminder_model: str = "fast"  # reads plain-language reminders
    history_messages: int = Field(default=10, ge=0, le=200)


class NewsConfig(_Strict):
    enabled: bool = True
    time: str = "08:00"
    model: str = "smart"
    max_items: int = Field(default=10, ge=1, le=30)
    feeds: list[str] = Field(default_factory=list)

    @field_validator("time")
    @classmethod
    def _time_format(cls, value: str) -> str:
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError('must be a quoted 24-hour time such as "08:00"')
        return value

    @field_validator("feeds")
    @classmethod
    def _feed_urls(cls, value: list[str]) -> list[str]:
        for url in value:
            if not url.startswith(("http://", "https://")):
                raise ValueError(f"feed {url!r} must start with http:// or https://")
        return value

    @property
    def at(self) -> time:
        hour, minute = self.time.split(":")
        return time(int(hour), int(minute))


class HealthConfig(_Strict):
    enabled: bool = True
    every_minutes: int = Field(default=15, ge=1)
    disk_alert_percent: float = Field(default=85, gt=0, le=100)
    memory_alert_percent: float = Field(default=90, gt=0, le=100)
    repeat_alert_hours: float = Field(default=6, gt=0)


class TasksConfig(_Strict):
    news: NewsConfig = Field(default_factory=NewsConfig)
    health: HealthConfig = Field(default_factory=HealthConfig)


class SearchConfig(_Strict):
    enabled: bool = True
    url: str = "http://127.0.0.1:8888"
    automatic: bool = True  # also search when a message asks for the weather, news and so on
    max_results: int = Field(default=5, ge=1, le=10)

    @field_validator("url")
    @classmethod
    def _url_format(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("must start with http:// or https://")
        return value.rstrip("/")


class WebConfig(_Strict):
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)


class AppConfig(_Strict):
    timezone: str = "Asia/Kolkata"
    models: dict[str, ModelConfig] = Field(min_length=1)
    chat: ChatConfig = Field(default_factory=ChatConfig)
    tasks: TasksConfig = Field(default_factory=TasksConfig)
    search: SearchConfig = Field(default_factory=SearchConfig)
    web: WebConfig = Field(default_factory=WebConfig)

    @field_validator("models")
    @classmethod
    def _model_names(cls, value: dict[str, ModelConfig]) -> dict[str, ModelConfig]:
        for key in value:
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", key):
                raise ValueError(f"{key!r} must be lower-case letters, digits or _ (max 32)")
            if key in RESERVED_NAMES:
                raise ValueError(f"{key!r} is already a bot command, so choose another name")
        return value

    @model_validator(mode="after")
    def _models_exist(self) -> AppConfig:
        for setting, key in [
            ("chat.default_model", self.chat.default_model),
            ("chat.reminder_model", self.chat.reminder_model),
            ("tasks.news.model", self.tasks.news.model),
        ]:
            if key not in self.models:
                raise ValueError(f"{setting} is {key!r}, which is not listed under models")
        return self

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except Exception as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def _explain(exc: ValidationError, source: str) -> str:
    # Input values are left out on purpose: one of them could be the bot token.
    lines = [f"Invalid settings in {source}:"]
    for err in exc.errors(include_input=False, include_url=False):
        name = ".".join(str(part) for part in err["loc"]) or "settings"
        if source == ".env":
            name = name.upper()
        lines.append(f"  - {name}: {err['msg']}")
    return "\n".join(lines)


def load_env(env_file: str | Path = ".env") -> Env:
    try:
        return Env(_env_file=env_file)
    except ValidationError as exc:
        raise ConfigError(_explain(exc, ".env")) from None


def load_config(path: str | Path = "config.yaml") -> AppConfig:
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"Cannot read {path}: {exc.strerror}") from None
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} is empty or not a list of settings")
    try:
        return AppConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(_explain(exc, str(path))) from None
