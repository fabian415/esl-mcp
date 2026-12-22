"""Configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


def default_cache_dir() -> str:
    """%LOCALAPPDATA%/esl-mcp on Windows, ~/.cache/esl-mcp elsewhere."""
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "esl-mcp")


@dataclass(frozen=True)
class Settings:
    # ESL server root, without /esl, e.g. http://esl.example.com
    base_url: str
    # Basic auth (ESL account), or a pre-issued JWT sent as Bearer
    username: str | None = None
    password: str | None = None
    token: str | None = None
    verify_tls: bool = True
    timeout_sec: int = 30
    # Downloaded font files (for text measurement and local rendering)
    cache_dir: str = ""

    @staticmethod
    def from_env() -> "Settings":
        base_url = os.environ.get("ESL_BASE_URL", "").rstrip("/")
        if not base_url:
            raise RuntimeError("ESL_BASE_URL is required, e.g. http://esl.example.com")
        if base_url.endswith("/esl"):
            base_url = base_url[: -len("/esl")]
        username = os.environ.get("ESL_USERNAME") or None
        password = os.environ.get("ESL_PASSWORD") or None
        token = os.environ.get("ESL_TOKEN") or None
        if not token and not (username and password):
            raise RuntimeError("Set ESL_TOKEN, or both ESL_USERNAME and ESL_PASSWORD")
        return Settings(
            base_url=base_url,
            username=username,
            password=password,
            token=token,
            verify_tls=_bool("ESL_VERIFY_TLS", True),
            timeout_sec=_int("ESL_TIMEOUT_SEC", 30),
            cache_dir=os.environ.get("ESL_CACHE_DIR") or default_cache_dir(),
        )
