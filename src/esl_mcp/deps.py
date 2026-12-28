"""Shared dependencies handed to the tools."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .client import EslClient
from .config import Settings
from .confirm import ConfirmStore
from .fonts import FontStore
from .schema import BlobStore


@dataclass
class Deps:
    settings: Settings
    client: EslClient
    fonts: FontStore
    blobs: BlobStore = field(default_factory=BlobStore)
    confirm: ConfirmStore = field(default_factory=ConfirmStore)
    # confirm_action executors by action name: async (deps, pending) -> tool result
    actions: dict[str, Any] = field(default_factory=dict)
    # Google Fonts catalogue client (font_tools.gfonts creates it on first use)
    gfonts: Any = None
