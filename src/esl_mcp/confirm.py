"""Single-use, expiring confirmation tokens for saving templates.

request_save_template checks the template and stores what it will send behind a token;
confirm_action(token) sends it. confirm_action takes only the token, never the template, so
the model cannot save anything without first going through the step that shows the user what
will be saved and tells the model to ask.

In memory only: tokens die with the process.
"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Pending:
    action: str
    params: dict[str, Any]
    expires_at: float
    summary: dict[str, Any] = field(default_factory=dict)


class ConfirmStore:
    def __init__(self, ttl_sec: int = 600, clock=time.monotonic):
        self.ttl_sec = ttl_sec
        self._clock = clock
        self._items: dict[str, Pending] = {}
        self._lock = threading.Lock()

    def issue(self, action: str, params: dict[str, Any], summary: dict[str, Any] | None = None) -> str:
        now = self._clock()
        token = secrets.token_urlsafe(16)
        with self._lock:
            self._purge(now)
            self._items[token] = Pending(action, params, now + self.ttl_sec, summary or {})
        return token

    def consume(self, token: str) -> Pending:
        """Return and remove the pending action; KeyError if unknown, used or expired."""
        now = self._clock()
        with self._lock:
            self._purge(now)
            item = self._items.pop(str(token or "").strip(), None)
        if item is None:
            raise KeyError("confirm_token is unknown, already used, or expired")
        return item

    def _purge(self, now: float) -> None:
        for k in [k for k, v in self._items.items() if v.expires_at <= now]:
            del self._items[k]
