"""Chooses which model answers a message."""

from __future__ import annotations

from .config import AppConfig, ModelConfig
from .storage import Storage

_SETTING = "chat_model"


class ModelRouter:
    def __init__(self, config: AppConfig, storage: Storage):
        self._config = config
        self._storage = storage

    @property
    def names(self) -> list[str]:
        return list(self._config.models)

    @property
    def current(self) -> str:
        saved = self._storage.get_setting(_SETTING)
        # A saved model may have been removed from config.yaml since.
        if saved in self._config.models:
            return saved
        return self._config.chat.default_model

    def switch(self, key: str) -> None:
        self._storage.set_setting(_SETTING, key)

    def model(self, key: str | None = None) -> ModelConfig:
        """The model for a key, or the currently selected one."""
        return self._config.models[key or self.current]

    def is_installed(self, key: str, installed: list[str]) -> bool:
        name = self.model(key).name
        return (name if ":" in name else f"{name}:latest") in installed
