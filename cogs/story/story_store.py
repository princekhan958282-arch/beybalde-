"""
cogs/story/story_store.py — persistence & game-catalog helpers for Story Mode.

Reads `DB.USER_STORE` dynamically on every call so runtime MySQL rebinding in
`utils.database._init_mysql()` is always respected.
"""

from __future__ import annotations

import io
import ipaddress
import json
import logging
import secrets
import time
import urllib.parse
from typing import Any, Optional

from PIL import Image, ImageOps

log = logging.getLogger("beyblade_bot.story.store")

MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_URL_LENGTH = 512
ALLOWED_KINDS = ("avatar", "bg")
SPEAKER_TYPES = ("none", "player", "npc", "avatar", "bey")
ACTIVE_SIDES = ("left", "right", "narrator")
K_CAMPAIGNS = "story_campaigns"
K_ADMIN_REWARD_BLADES = "admin_approved_reward_blades"
ADMIN_ONLY_REWARD_RARITIES = frozenset({"exclusive", "state exclusive"})
ULTIMATE_REWARD_RARITIES = frozenset({"ultimate"})
RESTRICTED_REWARD_RARITIES = ADMIN_ONLY_REWARD_RARITIES | ULTIMATE_REWARD_RARITIES


def _store():
    from utils import database as DB
    return DB.USER_STORE


def new_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time()):x}_{secrets.token_hex(3)}"


class ImageIngestError(ValueError):
    """Raised when an uploaded story image cannot be processed safely."""


def ingest_image_bytes(raw_bytes: bytes, kind: str = "avatar") -> tuple[bytes, str]:
    """Validate, orient, resize, and encode an uploaded image as WebP."""
    if kind not in ALLOWED_KINDS:
        raise ImageIngestError("Image kind must be 'avatar' or 'bg'.")
    if not raw_bytes:
        raise ImageIngestError("The uploaded image file is empty.")
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise ImageIngestError("Image exceeds the 8 MB limit.")

    try:
        with Image.open(io.BytesIO(raw_bytes)) as src:
            src.load()
            img = ImageOps.exif_transpose(src)
            if kind == "avatar":
                img = img.convert("RGBA")
                img.thumbnail((640, 640), Image.LANCZOS)
            else:
                img = img.convert("RGB")
                img = ImageOps.fit(img, (1280, 720), method=Image.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="WEBP", quality=88, method=4)
            return out.getvalue(), "image/webp"
    except ImageIngestError:
        raise
    except Exception as exc:
        raise ImageIngestError(
            "Unsupported or corrupted image. Upload PNG, JPG, or WEBP."
        ) from exc


def _invalidate_card_cache(asset_id: Optional[str] = None) -> None:
    try:
        from utils import story_card
        story_card.invalidate_asset(asset_id)
    except Exception:
        pass


# ── Config ───────────────────────────────────────────────────────────────────
def config_get(key: str, default: Any = None) -> Any:
    raw = _store().story_config_get(key)
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError, TypeError):
        return default


def config_put(key: str, value: Any) -> None:
    _store().story_config_put(key, json.dumps(value))


def is_disallowed_ip(ip_obj) -> bool:
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_image_url_syntax(url_str: str) -> str:
    """Validate an HTTP(S) image URL and reject obvious local/private hosts."""
    clean = str(url_str or "").strip()
    if not clean or len(clean) > MAX_URL_LENGTH:
        raise ImageIngestError("Enter an http:// or https:// image URL (max 512 chars).")
    parsed = urllib.parse.urlparse(clean)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not host:
        raise ImageIngestError("Enter a valid http:// or https:// image URL.")
    if "discord.com/channels/" in clean:
        raise ImageIngestError("Paste a direct image URL (not a Discord message link).")
    if host in ("localhost",) or host.endswith((".localhost", ".local", ".internal")):
        raise ImageIngestError("Private or local network image URLs are not allowed.")
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None and is_disallowed_ip(ip_obj):
        raise ImageIngestError("Private or local network image URLs are not allowed.")
    return clean


# ── Assets ───────────────────────────────────────────────────────────────────
def save_asset(kind: str, name: str, raw_bytes: bytes,
               created_by: Optional[int] = None,
               asset_id: Optional[str] = None) -> dict:
    webp_bytes, mime = ingest_image_bytes(raw_bytes, kind=kind)
    aid = asset_id or new_id("ast")
    row = {
        "asset_id": aid,
        "kind": kind,
        "name": (str(name or "").strip() or "Asset")[:120],
        "mime": mime,
        "data": webp_bytes,
        "image_url": None,
        "created_by": str(created_by) if created_by is not None else None,
        "created_at": time.time(),
    }
    _store().story_asset_put(row)
    _invalidate_card_cache(aid)
    return row


def save_url_asset(kind: str, name: str, image_url: str,
                   created_by: Optional[int] = None,
                   asset_id: Optional[str] = None) -> dict:
    """Store a URL-backed image asset with zero image blob bytes in the DB."""
    if kind not in ALLOWED_KINDS:
        raise ImageIngestError("Image kind must be 'avatar' or 'bg'.")
    clean_url = validate_image_url_syntax(image_url)
    aid = asset_id or new_id("ast")
    row = {
        "asset_id": aid,
        "kind": kind,
        "name": (str(name or "").strip() or "Asset")[:120],
        "mime": "image/url",
        "data": b"",
        "image_url": clean_url,
        "created_by": str(created_by) if created_by is not None else None,
        "created_at": time.time(),
    }
    _store().story_asset_put(row)
    _invalidate_card_cache(aid)
    return row


def get_asset(asset_id: str) -> Optional[dict]:
    if not asset_id:
        return None
    return _store().story_asset_get(asset_id)


def list_assets(kind: Optional[str] = None) -> list[dict]:
    return _store().story_asset_list(kind=kind)


def delete_asset(asset_id: str) -> bool:
    ok = _store().story_asset_delete(asset_id)
    if ok:
        _invalidate_card_cache(asset_id)
    return ok


# ── Cast Characters ──────────────────────────────────────────────────────────
def save_character(name: str, tagline: str = "", accent_color: str = "#3B82F6",
                   asset_id: Optional[str] = None,
                   created_by: Optional[int] = None,
                   char_id: Optional[str] = None) -> dict:
    cid = char_id or new_id("chr")
    row = {
        "char_id": cid,
        "name": (str(name or "").strip() or "Character")[:80],
        "tagline": str(tagline or "").strip()[:200],
        "accent_color": normalize_hex_color(accent_color),
        "asset_id": asset_id,
        "created_by": str(created_by) if created_by is not None else None,
        "updated_at": time.time(),
    }
    _store().story_char_put(row)
    return row


def get_character(char_id: str) -> Optional[dict]:
    if not char_id:
        return None
    return _store().story_char_get(char_id)


def list_characters() -> list[dict]:
    return _store().story_char_list()


def delete_character(char_id: str) -> bool:
    return _store().story_char_delete(char_id)


def normalize_hex_color(value: Optional[str], default: str = "#3B82F6") -> str:
    raw = str(value or "").strip()
    if raw.startswith("#"):
        raw = raw[1:]
    if len(raw) == 6 and all(c in "0123456789abcdefABCDEF" for c in raw):
        return "#" + raw.upper()
    presets = {
        "blue": "#3B82F6",
        "red": "#EF4444",
        "gold": "#F59E0B",
        "yellow": "#FACC15",
        "green": "#10B981",
        "purple": "#A855F7",
        "pink": "#EC4899",
        "cyan": "#06B6D4",
        "orange": "#F97316",
    }
    return presets.get(str(value or "").strip().lower(), default)


# ── Chapters ─────────────────────────────────────────────────────────────────
def _reward_blade_entry(blade_name: Optional[str]) -> Optional[dict]:
    if not blade_name:
        return None
    from utils import database as DB
    return DB.beyblade_ref(str(blade_name).strip())


def _reward_blade_rarity(blade_name: Optional[str]) -> str:
    blade = _reward_blade_entry(blade_name)
    if not blade:
        return ""
    return str(blade.get("rarity") or "").strip().lower()


def is_restricted_reward_blade(blade_name: Optional[str]) -> bool:
    """True when ``blade_name`` has a rarity or owner lock restricted from plain Storywriter rewards."""
    blade = _reward_blade_entry(blade_name)
    if not blade:
        return False
    from utils.availability import is_owner_bound
    rarity = str(blade.get("rarity") or "").strip().lower()
    return rarity in RESTRICTED_REWARD_RARITIES or is_owner_bound(blade)


def is_admin_only_reward_blade(blade_name: Optional[str]) -> bool:
    """True when ``blade_name`` is Exclusive / State Exclusive / owner-bound (Admin-only even for Developers)."""
    blade = _reward_blade_entry(blade_name)
    if not blade:
        return False
    from utils.availability import is_owner_bound
    rarity = str(blade.get("rarity") or "").strip().lower()
    return rarity in ADMIN_ONLY_REWARD_RARITIES or is_owner_bound(blade)


def _get_admin_approved_reward_blades() -> dict[str, str]:
    raw = config_get(K_ADMIN_REWARD_BLADES, {})
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): str(v).strip()
        for k, v in raw.items()
        if k and v and str(v).strip()
    }


def _set_admin_approved_reward_blade(chapter_id: str, blade_name: Optional[str]) -> None:
    cur = _get_admin_approved_reward_blades()
    cid = str(chapter_id)
    clean = str(blade_name).strip() if blade_name else ""
    if clean:
        if cur.get(cid) == clean:
            return
        cur[cid] = clean
    else:
        if cid not in cur:
            return
        cur.pop(cid, None)
    config_put(K_ADMIN_REWARD_BLADES, cur)


def is_restricted_reward_blade_approved(
    chapter_id: str,
    blade_name: Optional[str],
    *,
    created_by: Optional[str] = None,
) -> bool:
    """True if a restricted reward blade on ``chapter_id`` was Bot Admin-approved."""
    if not blade_name:
        return False
    clean = str(blade_name).strip().lower()
    approved = _get_admin_approved_reward_blades()
    if chapter_id in approved:
        return approved[chapter_id].strip().lower() == clean
    if created_by is not None:
        from . import story_permissions as SP
        return SP.is_admin_id(created_by)
    return False


def save_chapter(title: str, description: str = "", *,
                 chapter_id: Optional[str] = None,
                 sort_order: Optional[int] = None,
                 cover_asset_id: Optional[str] = None,
                 published: bool = False,
                 unlock_chapter_id: Optional[str] = None,
                 reward_coins: int = 0,
                 reward_xp: int = 0,
                 reward_blade: Optional[str] = None,
                 reward_avatar_id: Optional[str] = None,
                 created_by: Optional[int] = None,
                 edited_by: Any = None,
                 allow_restricted_blade: Optional[bool] = None) -> dict:
    existing = get_chapter(chapter_id) if chapter_id else None
    clean_blade = str(reward_blade).strip() if reward_blade else None
    prev_blade = str(existing.get("reward_blade") or "").strip() or None if existing else None
    blade_changed = (existing is None) or (clean_blade or "").lower() != (prev_blade or "").lower()

    if edited_by is not None:
        from . import story_permissions as SP
        can_use_restricted = SP.can_set_reward_blade(edited_by, clean_blade)
        is_privileged_actor = SP.is_admin(edited_by) or SP.is_developer(edited_by)
    elif allow_restricted_blade is not None:
        can_use_restricted = bool(allow_restricted_blade)
        is_privileged_actor = bool(allow_restricted_blade)
    elif created_by is not None:
        from . import story_permissions as SP
        is_privileged_actor = SP.is_admin_id(created_by)
        can_use_restricted = is_privileged_actor
    else:
        can_use_restricted = False
        is_privileged_actor = False

    restricted = is_restricted_reward_blade(clean_blade)
    if restricted and blade_changed and not can_use_restricted:
        if is_admin_only_reward_blade(clean_blade):
            raise PermissionError(
                "Only Bot Admins can set Exclusive or State Exclusive Beyblades as chapter rewards."
            )
        raise PermissionError(
            "Only Bot Admins or Developers can set Ultimate Beyblades as chapter rewards."
        )

    if sort_order is None:
        if existing is not None:
            sort_order = int(existing.get("sort_order", 0))
        else:
            all_ch = list_chapters(published_only=False)
            sort_order = (max((int(c.get("sort_order", 0)) for c in all_ch), default=-1) + 1)
    cid = chapter_id or new_id("chp")
    row = {
        "chapter_id": cid,
        "sort_order": int(sort_order),
        "title": (str(title or "").strip() or "Untitled Chapter")[:100],
        "description": str(description or "").strip()[:1000],
        "cover_asset_id": cover_asset_id,
        "published": bool(published),
        "unlock_chapter_id": unlock_chapter_id or None,
        "reward_coins": max(0, int(reward_coins or 0)),
        "reward_xp": max(0, int(reward_xp or 0)),
        "reward_blade": clean_blade,
        "reward_avatar_id": reward_avatar_id or None,
        "created_by": (
            existing.get("created_by")
            if existing and existing.get("created_by") is not None
            else (str(created_by) if created_by is not None else None)
        ),
        "updated_at": time.time(),
    }
    _store().story_chapter_put(row)
    if restricted:
        if can_use_restricted and is_privileged_actor and (blade_changed or allow_restricted_blade is True):
            _set_admin_approved_reward_blade(cid, clean_blade)
    elif existing is not None and is_restricted_reward_blade(prev_blade):
        _set_admin_approved_reward_blade(cid, None)
    return row


def get_chapter(chapter_id: str) -> Optional[dict]:
    if not chapter_id:
        return None
    return _store().story_chapter_get(chapter_id)


def list_chapters(published_only: bool = False) -> list[dict]:
    return _store().story_chapter_list(published_only=published_only)


def delete_chapter(chapter_id: str) -> bool:
    ok = _store().story_chapter_delete(chapter_id)
    if ok:
        _set_admin_approved_reward_blade(chapter_id, None)
    return ok


# ── Scenes ───────────────────────────────────────────────────────────────────
def save_scene(chapter_id: str, *,
               scene_id: Optional[str] = None,
               scene_order: Optional[int] = None,
               left_type: str = "none",
               left_ref: Optional[str] = None,
               right_type: str = "none",
               right_ref: Optional[str] = None,
               active_side: str = "left",
               speaker_override: Optional[str] = None,
               dialogue: str = "",
               bg_asset_id: Optional[str] = None,
               battle_json: Optional[dict] = None,
               choices_json: Optional[list] = None) -> dict:
    existing = get_scene(scene_id) if scene_id else None
    if scene_order is None:
        if existing is not None:
            scene_order = int(existing.get("scene_order", 0))
        else:
            scenes = list_scenes(chapter_id)
            scene_order = (max((int(s.get("scene_order", 0)) for s in scenes), default=-1) + 1)

    ltype = left_type if left_type in SPEAKER_TYPES else "none"
    rtype = right_type if right_type in SPEAKER_TYPES else "none"
    side = active_side if active_side in ACTIVE_SIDES else "left"
    sid = scene_id or new_id("scn")
    row = {
        "scene_id": sid,
        "chapter_id": str(chapter_id),
        "scene_order": int(scene_order),
        "left_type": ltype,
        "left_ref": left_ref if ltype != "none" else None,
        "right_type": rtype,
        "right_ref": right_ref if rtype != "none" else None,
        "active_side": side,
        "speaker_override": (str(speaker_override).strip()[:80]
                             if speaker_override and str(speaker_override).strip()
                             else None),
        "dialogue": str(dialogue or "").strip()[:1200],
        "bg_asset_id": bg_asset_id or None,
        "battle_json": battle_json if isinstance(battle_json, dict) else None,
        "choices_json": choices_json if isinstance(choices_json, list) else [],
        "updated_at": time.time(),
    }
    _store().story_scene_put(row)
    return row


def get_scene(scene_id: str) -> Optional[dict]:
    if not scene_id:
        return None
    return _store().story_scene_get(scene_id)


def list_scenes(chapter_id: str) -> list[dict]:
    return _store().story_scene_list(chapter_id)


def delete_scene(scene_id: str) -> bool:
    scene = get_scene(scene_id)
    ok = _store().story_scene_delete(scene_id)
    if ok and scene:
        remaining = list_scenes(scene["chapter_id"])
        if remaining:
            reorder_scenes(scene["chapter_id"], [s["scene_id"] for s in remaining])
    return ok


def reorder_scenes(chapter_id: str, ordered_ids: list[str]) -> None:
    _store().story_scene_reorder(chapter_id, ordered_ids)


# ── Player Progress Helpers ──────────────────────────────────────────────────
def all_campaign_progress(profile: Optional[dict]) -> dict:
    raw = (profile or {}).get(K_CAMPAIGNS)
    return dict(raw) if isinstance(raw, dict) else {}


def chapter_progress(profile: Optional[dict], chapter_id: str) -> dict:
    raw = all_campaign_progress(profile).get(str(chapter_id))
    if not isinstance(raw, dict):
        return {"scene_idx": 0, "cleared": False, "battles_won": [], "reward_claimed": False}
    return {
        "scene_idx": max(0, int(raw.get("scene_idx") or 0)),
        "cleared": bool(raw.get("cleared")),
        "battles_won": list(raw.get("battles_won") or []),
        "reward_claimed": bool(raw.get("reward_claimed")),
    }


def is_chapter_cleared(profile: Optional[dict], chapter_id: str) -> bool:
    return chapter_progress(profile, chapter_id)["cleared"]


def is_chapter_unlocked(profile: Optional[dict], chapter: dict) -> tuple[bool, str]:
    req_id = chapter.get("unlock_chapter_id")
    if not req_id:
        return True, ""
    if is_chapter_cleared(profile, req_id):
        return True, ""
    req = get_chapter(req_id)
    req_title = req["title"] if req else "the previous chapter"
    return False, f"🔒 Clear **{req_title}** first to unlock this chapter."


# ── In-Game Catalog Search (Any Blade / Any Avatar) ──────────────────────────
def search_beys(query: str = "", limit: int = 25, *,
                exclude_rarities: Optional[set[str] | frozenset[str]] = None,
                exclude_owner_bound: bool = False) -> list[dict]:
    from utils import database as DB
    from utils.availability import is_owner_bound
    roster = DB.load_beyblades() or {}
    q = str(query or "").strip().lower()
    excluded = {str(r).strip().lower() for r in (exclude_rarities or ()) if str(r).strip()}
    items = []
    for key, blade in roster.items():
        if not isinstance(blade, dict):
            continue
        name = str(blade.get("name") or key)
        btype = str(blade.get("type") or "")
        rarity = str(blade.get("rarity") or "")
        if excluded and rarity.strip().lower() in excluded:
            continue
        if exclude_owner_bound and is_owner_bound(blade):
            continue
        if q and q not in name.lower() and q not in str(key).lower() and q not in btype.lower():
            continue
        items.append({"name": name, "type": btype, "rarity": rarity, "blade": blade})
    items.sort(key=lambda x: x["name"].lower())
    return items[:max(1, int(limit))]


def search_avatars(query: str = "", limit: int = 25) -> list[dict]:
    from cogs.avatar.avatar_engine import avatar_engine
    q = str(query or "").strip().lower()
    all_cards = avatar_engine.get_all_avatars() or []
    items = []
    for card in all_cards:
        if not isinstance(card, dict):
            continue
        cid = str(card.get("id") or "")
        name = str(card.get("name") or cid)
        rarity = str(card.get("rarity") or "")
        atype = str(card.get("type") or "")
        if q and q not in name.lower() and q not in cid.lower() and q not in rarity.lower():
            continue
        items.append(card)
    items.sort(key=lambda c: str(c.get("name") or "").lower())
    return items[:max(1, int(limit))]


def speaker_label(speaker_type: str, ref: Optional[str], *,
                  player_name: str = "You") -> str:
    if speaker_type == "none":
        return "None"
    if speaker_type == "player":
        return f"You ({player_name})"
    if speaker_type == "npc":
        ch = get_character(ref or "")
        return ch["name"] if ch else "Unknown NPC"
    if speaker_type == "avatar":
        from cogs.avatar.avatar_engine import avatar_engine
        card = avatar_engine.get_avatar(ref or "")
        return card["name"] if card else (ref or "Avatar")
    if speaker_type == "bey":
        from utils import database as DB
        blade = DB.get_beyblade(ref or "")
        return blade["name"] if blade else (ref or "Beyblade")
    return "Speaker"
