"""Shared dependencies handed to the tools."""

from __future__ import annotations

from dataclasses import dataclass, field

from .client import EslClient
from .config import Settings
from .fonts import FontStore
from .schema import BlobStore


@dataclass
class Deps:
    settings: Settings
    client: EslClient
    fonts: FontStore
    blobs: BlobStore = field(default_factory=BlobStore)
