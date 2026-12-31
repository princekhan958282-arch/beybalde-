"""Runtime selector for Beycord's info-card designs.

V2 is the default.  The exact pre-redesign implementation is preserved in
``info_card_legacy.py`` and can be restored instantly by setting
``data/config.json`` -> ``{"info_card_version": "legacy"}`` or the environment
variable ``BEYCORD_INFO_CARD_VERSION=legacy``.  The config file is read for
every render, so changing it does not require a code revert.
"""
from __future__ import annotations

from utils.render_workers import render_card as _render_worker

import asyncio
import json
import os
from typing import Optional

from . import info_card_legacy as legacy
from . import info_card_v2 as v2
from . import info_card_shop as shop_card

CARD_ENABLED = True
last_engine = "none"
last_render_error = ""

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CONFIG = os.path.join(_ROOT, "data", "config.json")


def selected_version() -> str:
    env = os.getenv("BEYCORD_INFO_CARD_VERSION", "").strip().lower()
    if env:
        return env
    try:
        with open(_CONFIG, "r", encoding="utf-8") as fh:
            cfg = json.load(fh) or {}
        return str(cfg.get("info_card_version", "v2")).strip().lower()
    except Exception:
        return "v2"


def using_v2() -> bool:
    return selected_version() not in {"legacy", "old", "v1", "1"}


async def render_info_card(blade: dict, parts: Optional[dict] = None, info_theme: str = "default"):
    global last_engine, last_render_error
    last_engine, last_render_error = "none", ""
    if not CARD_ENABLED:
        return None
    if str(info_theme).lower() == "winter_stadium_info":
        from . import info_card_winter as winter_card
        custom = await _render_worker(winter_card.render, blade, parts)
        if custom is not None:
            last_engine = "winter/pillow"
            return custom
    if str(info_theme).lower() == "beycbot_2ability":
        custom = await _render_worker(shop_card.render, blade)
        if custom is not None:
            last_engine = "beycbot/pillow"
            return custom
    if using_v2():
        result = await v2.render_info_card(blade, parts=parts)
        last_engine, last_render_error = v2.last_engine, v2.last_render_error
        return result
    result = await legacy.render_info_card(blade, parts=parts)
    last_engine = f"legacy/{legacy.last_engine}"
    return result


def clear_cache() -> None:
    try:
        v2.clear_cache()
    except Exception:
        pass
    try:
        legacy.clear_cache()
    except Exception:
        pass


def refresh_art_index() -> None:
    try:
        v2.refresh_art_index()
    except Exception:
        pass
    try:
        legacy.refresh_art_index()
    except Exception:
        pass


async def shutdown() -> None:
    # V2 is Pillow-only.  Legacy owns the shared Chromium browser used by the
    # old info card and by boss_card.py, so its shutdown remains authoritative.
    try:
        await legacy.shutdown()
    except Exception:
        pass


# Preserve the old helper/API surface.  Several existing renderers and smoke
# tests import these from utils.info_card even though the visible ;info renderer
# is now V2.
_named = legacy._named
card_filename = legacy.card_filename
build_html = legacy.build_html
theme_for = legacy.theme_for
_TYPE_LABEL = legacy._TYPE_LABEL
_SPIN_ICON = legacy._SPIN_ICON
_collect_abilities = legacy._collect_abilities
_chip_for = legacy._chip_for
_stat_rows = legacy._stat_rows
_stat_total = legacy._stat_total
_parts_slots = legacy._parts_slots
_get_context = legacy._get_context


def __getattr__(name: str):
    # Mutable browser state (_browser, _browser_unavailable, etc.) must be read
    # live from legacy rather than copied once at import time.
    return getattr(legacy, name)
