"""Everything validate / render need to know about one template: panel, fonts, item data."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import panels
from .client import EslError, item_data
from .fonts import DEFAULT_FONT, FontStore, parse_font_family
from .schema import TEXT_TYPES


@dataclass
class Context:
    content: dict
    panel: dict | None
    canvas: tuple[int, int] | None
    palette: list[str] | None
    font_names: set[str]
    group: str | None
    group_found: bool
    # Field name -> Python type name seen in the item data (first item that has it)
    fields: dict[str, str]
    # Sample items: (code, data); the first one is the preview item
    samples: list[tuple[str, dict]]
    store: FontStore
    notes: list[str] = field(default_factory=list)


async def build_context(client, store: FontStore, content: dict, item_code: str | None = None,
                        sample_limit: int = 30) -> Context:
    notes: list[str] = []
    panel_map = await client.panel_types()
    panel = panel_map.get(content.get("value")) if isinstance(content.get("value"), str) else None
    direction = content.get("direction") if content.get("direction") in ("landscape", "portrait") else "landscape"
    canvas = panels.canvas_size(panel, direction) if panel else None
    pal = panels.palette(panel) if panel else None

    fonts = await client.fonts()
    font_names = {f.get("name") for f in fonts if f.get("name")}

    group = content.get("itemGroup") or None
    samples: list[tuple[str, dict]] = []
    group_found = False
    if group:
        try:
            items = await client.items(group=group, limit=sample_limit)
        except EslError as ex:
            items = []
            notes.append(f"could not read items of group '{group}': {ex}")
        group_found = bool(items)
        samples = [(str(it.get("code")), item_data(it)) for it in items]
    if item_code:
        chosen = next((s for s in samples if s[0] == item_code), None)
        if chosen is None:
            try:
                it = await client.item_by_code(item_code)
            except EslError:
                it = None
            if it:
                chosen = (str(it.get("code")), item_data(it))
            else:
                notes.append(f"item code '{item_code}' not found; using the group's first item")
        if chosen:
            samples = [chosen] + [s for s in samples if s[0] != chosen[0]]

    fields: dict[str, str] = {}
    for _, data in samples:
        for k, v in data.items():
            fields.setdefault(k, type(v).__name__)

    wanted = {DEFAULT_FONT}
    for it in content.get("items") or []:
        if isinstance(it, dict) and it.get("type") in TEXT_TYPES:
            wanted |= parse_font_family(it.get("fontfamily") if isinstance(it.get("fontfamily"), str) else None).names()
    paths = await store.ensure({n for n in wanted if n in font_names})
    missing_files = [n for n, p in paths.items() if p is None]
    if missing_files:
        notes.append("font files unavailable, text size checks are estimates: " + ", ".join(sorted(missing_files)))

    return Context(content, panel, canvas, pal, font_names, group, group_found, fields, samples, store, notes)


def sample_values(ctx: Context, key: str, limit: int = 30) -> list[tuple[str, str]]:
    """(item code, text) for a field across sample items, longest first."""
    from .schema import field_text
    vals = []
    for code, data in ctx.samples[:limit]:
        t = field_text(data, key)
        if t is not None:
            vals.append((code, t))
    return vals


def as_text(value: Any) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))
