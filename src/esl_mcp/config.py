"""Configuration loaded from environment variables."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw else default


WRITE_MODES = ("off", "create", "update")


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
    # Saving templates (phase 3), always behind request_save_template -> user -> confirm_action:
    #   off    - read-only server, no save tools
    #   create - may create new templates (default); existing templates are never changed
    #   update - may also overwrite existing templates
    write_mode: str = "create"
    confirm_ttl_sec: int = 600
    # Delete tools (request_delete_template / request_delete_items -> confirm_action): ESL_DELETE=on
    delete_enabled: bool = False
    # load_image: folders it may read pictures from (empty: any path)
    image_dirs: list[str] = field(default_factory=list)
    # search_google_fonts / preview_google_fonts / request_install_google_font (reach fonts.google.com)
    google_fonts: bool = True
    # Where the outside world reaches this server (HTTP only), e.g. https://mcp.example.com: turns on
    # preview_url links, served at <public_url>/preview/. Never put the secret MCP path in it.
    public_url: str = ""
    preview_ttl_sec: int = 1800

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
        write_mode = (os.environ.get("ESL_WRITE") or "create").strip().lower()
        if write_mode not in WRITE_MODES:
            raise RuntimeError(f"ESL_WRITE must be one of {', '.join(WRITE_MODES)}, not {write_mode!r}")
        public_url = (os.environ.get("ESL_PUBLIC_URL") or "").strip().rstrip("/")
        if public_url and not re.fullmatch(r"https?://[^/\s?#@]+", public_url):
            raise RuntimeError("ESL_PUBLIC_URL must be scheme and host only, e.g. https://mcp.example.com "
                               "(no path: the secret MCP path would leak into preview links)")
        return Settings(
            base_url=base_url,
            username=username,
            password=password,
            token=token,
            verify_tls=_bool("ESL_VERIFY_TLS", True),
            timeout_sec=_int("ESL_TIMEOUT_SEC", 30),
            cache_dir=os.environ.get("ESL_CACHE_DIR") or default_cache_dir(),
            write_mode=write_mode,
            confirm_ttl_sec=_int("ESL_CONFIRM_TTL_SEC", 600),
            delete_enabled=_bool("ESL_DELETE", False),
            public_url=public_url,
            preview_ttl_sec=_int("ESL_PREVIEW_TTL_SEC", 1800),
            google_fonts=_bool("ESL_GOOGLE_FONTS", True),
            image_dirs=[d for d in (os.environ.get("ESL_IMAGE_DIRS") or "").split(os.pathsep) if d.strip()],
        )
