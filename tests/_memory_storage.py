"""In-memory StorageBackend for tests. The application itself requires Postgres."""

from __future__ import annotations

import copy
import time
from typing import Any

from web.api.database import StorageBackend


class MemoryStorage(StorageBackend):
    """Dict-backed storage. Copies on the way in and out, like a real database."""

    def __init__(self):
        self.settings: dict[str, Any] = {}
        self.invite_tokens: dict[str, dict] = {}
        self.job_history: list[dict] = []
        self.last_write: float | None = None

    def get_setting(self, key: str, default: Any = None, *, strict: bool = False) -> Any:
        return copy.deepcopy(self.settings[key]) if key in self.settings else default

    def set_setting(self, key: str, value: Any) -> None:
        self.settings[key] = copy.deepcopy(value)
        self.last_write = time.time()

    def get_all_settings(self) -> dict[str, Any]:
        return copy.deepcopy(self.settings)

    def get_invite_tokens(self) -> dict[str, dict]:
        return copy.deepcopy(self.invite_tokens)

    def save_invite_token(self, token: str, data: dict) -> None:
        self.invite_tokens[token] = copy.deepcopy(data)

    def save_job_history(self, history: list[dict]) -> None:
        self.job_history = copy.deepcopy(history[-200:])

    def load_job_history(self) -> list[dict]:
        return copy.deepcopy(self.job_history)

    def has_setting(self, key: str) -> bool:
        return key in self.settings

    def last_settings_write(self) -> float | None:
        return self.last_write

    def add_setting(self, key: str, value: Any) -> bool:
        if key in self.settings:
            return False
        self.set_setting(key, value)
        return True

    def add_invite_token(self, token: str, data: dict) -> bool:
        if token in self.invite_tokens:
            return False
        self.save_invite_token(token, data)
        return True

    def add_job_history(self, history: list[dict]) -> bool:
        if self.job_history:
            return False
        self.save_job_history(history)
        return True
