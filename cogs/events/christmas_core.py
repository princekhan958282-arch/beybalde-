"""Pure, discord-free core logic for Beycord's Winter Stadium 2026 Christmas Event.

Keeping all time math, caps, Advent progression, Mystery Present Box loot tables,
Event Shop validation, Secret Santa anti-abuse checks, and Frost Dragoon raid
state/payout calculations here (without importing discord) makes the event
deterministic, auditable, and fast to unit test — matching utils/availability.py
and utils/xp_boost.py.
"""
from __future__ import annotations

import json
import math
import os
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

# ── Event Identity & Schedule (IST = UTC+05:30) ───────────────────────────────
EVENT_ID = "xmas_2026"
EVENT_TITLE = "Winter Stadium 2026"
EVENT_THEME_PROFILE = "winter_stadium"
EVENT_THEME_INFO = "winter_stadium_info"

IST = timezone(timedelta(hours=5, minutes=30))

# 30 active calendar days beginning Dec 24, 2026 00:00 IST.
EVENT_DURATION_DAYS = 30
EVENT_GRACE_DAYS = 2
EVENT_START_TS = int(datetime(2026, 12, 24, 0, 0, 0, tzinfo=IST).timestamp())
EVENT_END_TS = EVENT_START_TS + EVENT_DURATION_DAYS * 86400 - 1
EVENT_GRACE_END_TS = EVENT_END_TS + EVENT_GRACE_DAYS * 86400


def _event_date_label(ts: int) -> str:
    date = datetime.fromtimestamp(ts, tz=IST)
    return f"{date:%b} {date.day}, {date.year}"


EVENT_WINDOW_LABEL = f"{_event_date_label(EVENT_START_TS)} → {_event_date_label(EVENT_END_TS)} (IST)"
EVENT_GRACE_LABEL = f"{_event_date_label(EVENT_GRACE_END_TS)}, 23:59 IST"
EVENT_SCHEDULE_FOOTER = f"{EVENT_WINDOW_LABEL} • Shop grace period until {EVENT_GRACE_LABEL}"

# ── Balance & Anti-Abuse Knobs ────────────────────────────────────────────────
DAILY_GRIND_CAP = 350
DAILY_SPAWN_CAP = 200
DAILY_TOTAL_CAP = DAILY_GRIND_CAP + DAILY_SPAWN_CAP  # 550 hard cap across earned sources
TALA_BOSS_SPAWN_EVERY = 102
WINTER_BOX_PITY_MAX = 100
WINTER_DUP_SNOWFLAKES = 150
WINTER_COUPON_ITEM_COST = 1

# Tala Set (5 items eligible for the 100-open pity guarantee)
TALA_SET_ITEMS: tuple[dict[str, str], ...] = (
    {"id": "wolborg_silver", "kind": "bey", "name": "Wolborg (ウルボーグ)", "emoji": "🐺"},
    {"id": "avatar_bb_wolborg", "kind": "avatar", "name": "Wolborg (Bit Beast)", "emoji": "❄️"},
    {"id": "avatar_og_tala", "kind": "avatar", "name": "Tala (Blader Avatar)", "emoji": "🧑‍✈️"},
    {"id": EVENT_THEME_PROFILE, "kind": "profile_theme", "name": "Winter Stadium Profile Theme", "emoji": "🪪"},
    {"id": EVENT_THEME_INFO, "kind": "info_theme", "name": "Winter Stadium ;info Card", "emoji": "🌀"},
)

WINTER_LIMITED_BEYS: tuple[dict[str, str], ...] = (
    {"id": "BB174", "name": "Soar Phoenix", "emoji": "🔥"},
    {"id": "BB175", "name": "Beat Tyranno", "emoji": "🦖"},
)

REWARD_BATTLE_PLAY = 15
REWARD_BATTLE_WIN_BONUS = 25   # winner gets 15 + 25 = 40 total
REWARD_SPAWN_CATCH = 20
SPAWN_CATCH_PRESENT_CHANCE = 0.15
REWARD_STAMINA_MOVE = 5

FALLING_PRESENT_CHANCE = 0.25
FALLING_PRESENT_COOLDOWN_S = 15 * 60
FALLING_PRESENT_TIMEOUT_S = 120
FALLING_PRESENT_SF_MIN = 40
FALLING_PRESENT_SF_MAX = 80
FALLING_PRESENT_BOX_CHANCE = 0.35

GIFT_DAILY_LIMIT = 3
GIFT_MIN_ACCOUNT_AGE_S = 24 * 3600
GIFT_MAX_SNOWFLAKES_PER_GIFT = 500
GIFT_MAX_PRESENTS_PER_GIFT = 5

BOSS_NAME = "Frost Dragoon"
BOSS_COOLDOWN_S = 30
BOSS_WINDOW_S = 2 * 3600
BOSS_AUTO_SPAWN_COOLDOWN_S = 12 * 3600
BOSS_MIN_HP = 15_000
BOSS_MAX_HP = 150_000
BOSS_BASE_HP = 15_000
BOSS_HP_PER_PLAYER = 8_500
BOSS_CRIT_CHANCE = 0.15
BOSS_CRIT_MULT = 1.65
BOSS_SF_MIN_PARTICIPATION = 40
BOSS_COIN_MIN_PARTICIPATION = 2_000
BOSS_SF_POOL_BASE = 320
BOSS_SF_POOL_PER_PLAYER = 120
BOSS_COIN_POOL_BASE = 18_000
BOSS_COIN_POOL_PER_PLAYER = 6_000
BOSS_KILLER_BONUS_SF = 50
BOSS_TOP3_PRESENTS = (2, 1, 1)

MAX_EVENT_CODE_SNOWFLAKES = 50_000
MAX_EVENT_CODE_PRESENTS = 50

# ── Advent Calendar (5-day ladder) ────────────────────────────────────────────
ADVENT_DAYS: tuple[dict[str, Any], ...] = (
    {
        "day": 1,
        "label": "Day 1 — Winter Kickoff",
        "snowflakes": 100,
        "presents": 1,
        "coins": 3_000,
        "surge_minutes": 0,
        "avatar_pack": None,
        "info_theme": None,
    },
    {
        "day": 2,
        "label": "Day 2 — Christmas Day Special",
        "snowflakes": 200,
        "presents": 2,
        "coins": 7_500,
        "surge_minutes": 30,
        "avatar_pack": None,
        "info_theme": None,
    },
    {
        "day": 3,
        "label": "Day 3 — Frost Festival",
        "snowflakes": 150,
        "presents": 2,
        "coins": 5_000,
        "surge_minutes": 0,
        "avatar_pack": None,
        "info_theme": None,
    },
    {
        "day": 4,
        "label": "Day 4 — Blader's Eve",
        "snowflakes": 175,
        "presents": 2,
        "coins": 0,
        "surge_minutes": 0,
        "avatar_pack": "rare",
        "info_theme": None,
    },
    {
        "day": 5,
        "label": "Day 5 — Winter Stadium Finale",
        "snowflakes": 250,
        "presents": 3,
        "coins": 0,
        "surge_minutes": 0,
        "avatar_pack": None,
        "info_theme": EVENT_THEME_INFO,
        "dup_theme_snowflakes": 300,
    },
)

# ── Event Shop Catalog ────────────────────────────────────────────────────────
SHOP_ITEMS: dict[str, dict[str, Any]] = {
    "profile_theme": {
        "name": "Winter Stadium Profile Theme",
        "emoji": "🪪",
        "cost": 650,
        "daily_limit": None,
        "permanent": True,
        "kind": "profile_theme",
        "value": EVENT_THEME_PROFILE,
        "description": "Exclusive 2026 Midnight Winter & Gold Profile Card (kept forever).",
    },
    "info_theme": {
        "name": "Winter Stadium ;info Card",
        "emoji": "🌀",
        "cost": 650,
        "daily_limit": None,
        "permanent": True,
        "kind": "info_theme",
        "value": EVENT_THEME_INFO,
        "description": "Exclusive ;info Card for ALL Beys (Advent Day 5 fallback).",
    },
    "present": {
        "name": "Winter Box",
        "emoji": "🎁",
        "cost": 80,
        "daily_limit": None,
        "permanent": False,
        "kind": "present",
        "value": 1,
        "description": "Open with `;xmas open` for Tala Set (100-open pity), Winter Beys, packs, or Snowflakes.",
    },
    "xp_surge": {
        "name": "EXP Surge (60 min)",
        "emoji": "⚡",
        "cost": 220,
        "daily_limit": 3,
        "permanent": False,
        "kind": "surge_minutes",
        "value": 60,
        "description": "Activates or extends 10× EXP Surge by 60 minutes.",
    },
    "booster": {
        "name": "Booster Pack",
        "emoji": "📦",
        "cost": 250,
        "daily_limit": 3,
        "permanent": False,
        "kind": "booster_pack",
        "value": 1,
        "description": "Opens a Beyblade Booster Pack immediately.",
    },
    "avatar_rare": {
        "name": "Avatar Pack (Rare)",
        "emoji": "🖼️",
        "cost": 180,
        "daily_limit": 3,
        "permanent": False,
        "kind": "avatar_pack",
        "value": "rare",
        "description": "Queues a Rare Avatar Pack roll in `;avatarrewards`.",
    },
    "avatar_epic": {
        "name": "Avatar Pack (Epic)",
        "emoji": "✨",
        "cost": 320,
        "daily_limit": 2,
        "permanent": False,
        "kind": "avatar_pack",
        "value": "epic",
        "description": "Queues an Epic Avatar Pack roll in `;avatarrewards`.",
    },
    "coins": {
        "name": "Holiday Coin Pouch (15,000)",
        "emoji": "🪙",
        "cost": 150,
        "daily_limit": 5,
        "permanent": False,
        "kind": "coins",
        "value": 15_000,
        "description": "Instant +15,000 Beycoins.",
    },
}

# Friendly aliases for `;xmas buy <item>`
SHOP_ALIASES: dict[str, str] = {
    "profile": "profile_theme",
    "profile_card": "profile_theme",
    "winter_profile": "profile_theme",
    "winter_stadium": "profile_theme",
    "info": "info_theme",
    "info_card": "info_theme",
    "winter_info": "info_theme",
    "box": "present",
    "winter_box": "present",
    "winterbox": "present",
    "giftbox": "present",
    "presents": "present",
    "surge": "xp_surge",
    "xp": "xp_surge",
    "exp": "xp_surge",
    "pack": "booster",
    "booster_pack": "booster",
    "rare_avatar": "avatar_rare",
    "rare": "avatar_rare",
    "epic_avatar": "avatar_epic",
    "epic": "avatar_epic",
    "coin": "coins",
    "beycoins": "coins",
    "pouch": "coins",
}

# ── Announcement Preset ───────────────────────────────────────────────────────
XMAS2026_CODE_COMMAND = ";code create snowflakes:150,presents:2,coins:5000 uses:500 days:7"
XMAS2026_ANNOUNCEMENT = {
    "title": "🎄 WINTER STADIUM 2026 IS HERE! ❄️",
    "description": (
        f"From **{EVENT_WINDOW_LABEL}** *(shop grace period until {EVENT_GRACE_LABEL})*, "
        "celebrate Christmas in Beycord!\n\n"
        "• ❄️ **Earn Snowflakes** from battles, catches & stamina moves (350/day cap)\n"
        "• 📅 **5-Day Advent Calendar** — `;xmas claim` daily for rewards + **Winter Stadium `;info` Card** on Day 5\n"
        "• 🎁 **Falling Presents** drop randomly in spawn channels — click first to claim!\n"
        "• 🐉 **Frost Dragoon Raid Boss** spawns every 12h — team up with `;xmas boss attack`\n"
        "• 🎅 **Secret Santa** — gift presents or Snowflakes with `;xmas gift @user`\n"
        "• 🛒 **Exclusive Event Shop** — unlock the **Midnight Winter & Gold Profile Card** (`;xmas shop`)\n\n"
        "Use `/xmas` or `;xmas` to jump in! Don't forget to redeem the holiday code with `;redeem`!"
    ),
}

# ── Persistence for Guild Event State ─────────────────────────────────────────
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EVENT_STATE_PATH = os.path.join(_PROJECT_ROOT, "data", "christmas_2026.json")
_state_lock = threading.Lock()


class EventError(Exception):
    """Player-facing refusal from Christmas event actions."""


def load_event_state(path: str | None = None) -> dict:
    target = path or EVENT_STATE_PATH
    with _state_lock:
        if not os.path.exists(target):
            return {"override_phase": None, "guilds": {}}
        try:
            with open(target, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return {"override_phase": None, "guilds": {}}
            data.setdefault("override_phase", None)
            data.setdefault("guilds", {})
            return data
        except Exception:
            return {"override_phase": None, "guilds": {}}


def save_event_state(data: dict, path: str | None = None) -> None:
    target = path or EVENT_STATE_PATH
    with _state_lock:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, target)


def get_guild_state(data: dict, guild_id: int | str) -> dict:
    guilds = data.setdefault("guilds", {})
    gid = str(guild_id)
    gs = guilds.get(gid)
    if not isinstance(gs, dict):
        gs = {}
        guilds[gid] = gs
    gs.setdefault("active_players", {})      # {user_id_str: last_seen_ts}
    gs.setdefault("last_drop_ts", 0.0)
    gs.setdefault("last_boss_spawn_ts", 0.0)
    gs.setdefault("last_channel_id", None)
    gs.setdefault("boss", None)
    gs.setdefault("spawn_counter", 0)
    return gs


def register_guild_spawn(guild_state: dict) -> tuple[int, bool]:
    """Increment per-server spawn counter; return (count, should_spawn_tala)."""
    count = max(0, _as_int(guild_state.get("spawn_counter"))) + 1
    guild_state["spawn_counter"] = count
    return count, (count % TALA_BOSS_SPAWN_EVERY == 0)


# ── Time & Phase Helpers ──────────────────────────────────────────────────────

def now_ts(now: float | None = None) -> float:
    return time.time() if now is None else float(now)


def ist_date_str(now: float | None = None) -> str:
    return datetime.fromtimestamp(now_ts(now), tz=IST).date().isoformat()


def current_phase(now: float | None = None, *, override: str | None = None) -> str:
    """Return 'before', 'active', 'grace', or 'ended'."""
    if override in ("before", "active", "grace", "ended"):
        return override
    t = now_ts(now)
    if t < EVENT_START_TS:
        return "before"
    if t < EVENT_END_TS + 1:
        return "active"
    if t < EVENT_GRACE_END_TS + 1:
        return "grace"
    return "ended"


def is_earning_open(now: float | None = None, *, override: str | None = None) -> bool:
    return current_phase(now, override=override) == "active"


def is_shop_open(now: float | None = None, *, override: str | None = None) -> bool:
    return current_phase(now, override=override) in ("active", "grace")


def phase_target_ts(phase: str) -> int:
    if phase == "before":
        return EVENT_START_TS
    if phase == "active":
        return EVENT_END_TS
    if phase == "grace":
        return EVENT_GRACE_END_TS
    return EVENT_GRACE_END_TS


# ── Profile Schema & Pure Helpers ─────────────────────────────────────────────

def _as_int(value, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def ensure_event_profile(profile: dict, now: float | None = None) -> dict:
    """Ensure profile['xmas_2026'] exists with daily counters rolled over (IST)."""
    ev = profile.get(EVENT_ID)
    if not isinstance(ev, dict):
        ev = {}
        profile[EVENT_ID] = ev

    today = ist_date_str(now)
    ev["snowflakes"] = max(0, _as_int(ev.get("snowflakes")))
    ev["total_earned"] = max(0, _as_int(ev.get("total_earned")))
    ev["presents"] = max(0, _as_int(ev.get("presents")))
    ev["advent_day"] = max(0, min(len(ADVENT_DAYS), _as_int(ev.get("advent_day"))))
    ev.setdefault("advent_last_date", "")

    if ev.get("daily_date") != today:
        ev["daily_date"] = today
        ev["daily_earned"] = 0
        ev["daily_spawn_earned"] = 0
        ev["daily_total_earned"] = 0
    else:
        ev["daily_earned"] = max(0, _as_int(ev.get("daily_earned")))
        ev["daily_spawn_earned"] = max(0, _as_int(ev.get("daily_spawn_earned")))
        if "daily_total_earned" in ev:
            ev["daily_total_earned"] = max(0, _as_int(ev.get("daily_total_earned")))
        else:
            # Legacy profiles counted daily_spawn_earned inside daily_earned; avoid double-counting.
            ev["daily_total_earned"] = max(ev["daily_earned"], ev["daily_spawn_earned"])

    ev["winter_box_pity"] = max(0, min(WINTER_BOX_PITY_MAX, _as_int(ev.get("winter_box_pity"))))
    ev["winter_coupons"] = max(0, _as_int(ev.get("winter_coupons")))

    if ev.get("gifts_sent_date") != today:
        ev["gifts_sent_date"] = today
        ev["gifts_sent_count"] = 0
    else:
        ev["gifts_sent_count"] = max(0, _as_int(ev.get("gifts_sent_count")))

    shop_daily = ev.get("shop_daily")
    if not isinstance(shop_daily, dict) or shop_daily.get("date") != today:
        ev["shop_daily"] = {"date": today, "counts": {}}
    elif not isinstance(shop_daily.get("counts"), dict):
        shop_daily["counts"] = {}

    return ev


def grant_snowflakes(
    profile: dict,
    amount: int,
    *,
    capped: bool = True,
    respect_total_cap: bool = True,
    now: float | None = None,
) -> int:
    """Credit Snowflakes to profile['xmas_2026'].

    - ``capped=True`` enforces ``DAILY_GRIND_CAP`` (350) AND ``DAILY_TOTAL_CAP`` (550).
    - ``capped=False`` (Advent, Boxes, Drops, Boss, Codes) bypasses the 350 grind
      sub-cap but still respects the hard ``DAILY_TOTAL_CAP`` (550) unless
      ``respect_total_cap=False`` (used only for player-to-player Secret Santa gifts).
    Returns the actual amount granted.
    """
    amt = max(0, _as_int(amount))
    if amt <= 0:
        return 0
    ev = ensure_event_profile(profile, now)
    if capped:
        grind_rem = max(0, DAILY_GRIND_CAP - ev["daily_earned"])
        amt = min(amt, grind_rem)
    if respect_total_cap:
        total_rem = max(0, DAILY_TOTAL_CAP - ev["daily_total_earned"])
        amt = min(amt, total_rem)
    if amt <= 0:
        return 0
    if capped:
        ev["daily_earned"] += amt
    if respect_total_cap:
        ev["daily_total_earned"] += amt
    ev["snowflakes"] += amt
    ev["total_earned"] += amt
    return amt


def grant_spawn_snowflakes(
    profile: dict,
    amount: int,
    *,
    now: float | None = None,
) -> int:
    """Credit spawn-catch Snowflakes capped separately at DAILY_SPAWN_CAP (200) and DAILY_TOTAL_CAP (550)."""
    amt = max(0, _as_int(amount))
    if amt <= 0:
        return 0
    ev = ensure_event_profile(profile, now)
    spawn_rem = max(0, DAILY_SPAWN_CAP - ev["daily_spawn_earned"])
    total_rem = max(0, DAILY_TOTAL_CAP - ev["daily_total_earned"])
    grant = min(amt, spawn_rem, total_rem)
    if grant <= 0:
        return 0
    ev["daily_spawn_earned"] += grant
    ev["daily_total_earned"] += grant
    ev["snowflakes"] += grant
    ev["total_earned"] += grant
    return grant


def grant_presents(profile: dict, amount: int, *, now: float | None = None) -> int:
    amt = max(0, _as_int(amount))
    if amt <= 0:
        return 0
    ev = ensure_event_profile(profile, now)
    ev["presents"] += amt
    return amt


def grant_winter_coupons(profile: dict, amount: int = 1, *, now: float | None = None) -> int:
    amt = max(0, _as_int(amount))
    if amt <= 0:
        return 0
    ev = ensure_event_profile(profile, now)
    ev["winter_coupons"] = max(0, _as_int(ev.get("winter_coupons"))) + amt
    return amt


def extend_xp_surge(profile: dict, minutes: int, *, now: float | None = None) -> int:
    """Activate or extend utils.xp_boost.xp_surge_until by ``minutes``."""
    from utils.xp_boost import K_SURGE_UNTIL

    secs = max(0, int(minutes)) * 60
    t = now_ts(now)
    current_end = _as_int(profile.get(K_SURGE_UNTIL))
    base = current_end if current_end > t else t
    new_end = int(base + secs)
    profile[K_SURGE_UNTIL] = new_end
    return new_end


def claim_advent(profile: dict, *, now: float | None = None, override: str | None = None) -> dict:
    """Claim the next available Advent Calendar day (1–5, max once per IST day)."""
    if not is_earning_open(now, override=override):
        raise EventError(f"The Advent Calendar is only open during **{EVENT_WINDOW_LABEL}**.")

    ev = ensure_event_profile(profile, now)
    today = ist_date_str(now)
    if ev.get("advent_last_date") == today:
        raise EventError("You already claimed today's Advent reward! Come back after **00:00 IST**.")
    if ev["advent_day"] >= len(ADVENT_DAYS):
        raise EventError("You've already claimed all **5 Advent Calendar** rewards! Merry Christmas! 🎄")

    next_idx = ev["advent_day"]
    spec = ADVENT_DAYS[next_idx]
    ev["advent_day"] = next_idx + 1
    ev["advent_last_date"] = today

    sf = grant_snowflakes(profile, int(spec["snowflakes"]), capped=False, now=now)
    boxes = grant_presents(profile, int(spec["presents"]), now=now)
    coins = int(spec.get("coins") or 0)
    if coins:
        profile["coins"] = _as_int(profile.get("coins")) + coins
    surge_mins = int(spec.get("surge_minutes") or 0)
    if surge_mins:
        extend_xp_surge(profile, surge_mins, now=now)

    unlocked_info_theme = False
    dup_sf = 0
    if spec.get("info_theme"):
        from utils.info_card_cosmetics import grant_info_card_theme
        unlocked_info_theme = grant_info_card_theme(profile, spec["info_theme"], equip=True)
        if not unlocked_info_theme:
            dup_sf = grant_snowflakes(profile, int(spec.get("dup_theme_snowflakes") or 0), capped=False, now=now)

    return {
        "day": spec["day"],
        "label": spec["label"],
        "snowflakes": sf + dup_sf,
        "base_snowflakes": sf,
        "dup_theme_snowflakes": dup_sf,
        "presents": boxes,
        "coins": coins,
        "surge_minutes": surge_mins,
        "avatar_pack": spec.get("avatar_pack"),
        "info_theme": spec.get("info_theme") if unlocked_info_theme else None,
        "already_owned_theme": bool(spec.get("info_theme") and not unlocked_info_theme),
    }


def _legacy_avatar_ids(profile: dict) -> list[str]:
    """Collect legacy avatar IDs stored outside canonical avatar_inventory."""
    out: list[str] = []
    for key in ("owned_avatars", "avatars"):
        raw = profile.get(key)
        if isinstance(raw, (list, tuple, set)):
            for x in raw:
                if x:
                    out.append(str(x).strip())
    return out


def _pending_avatar_reward_ids(profile: dict) -> set[str]:
    """Extract lowercase avatar IDs with pending decisions from avatar_rewards."""
    raw = profile.get("avatar_rewards")
    rows = raw.values() if isinstance(raw, dict) else (raw if isinstance(raw, (list, tuple)) else ())
    pending: set[str] = set()
    for r in rows:
        if not isinstance(r, dict):
            continue
        state = str(r.get("state") or "pending").strip().lower()
        if state == "pending":
            aid = str(r.get("avatar_id") or "").strip().lower()
            if aid:
                pending.add(aid)
    return pending


def _grant_canonical_avatar(profile: dict, avatar_id: str) -> bool:
    """Grant an avatar into canonical avatar_inventory (migrating legacy keys)."""
    legacy = _legacy_avatar_ids(profile)
    try:
        from cogs.avatar import avatar_collection as AC
    except ImportError:
        # Pure discord-free fallback matching avatar_collection.migrate + grant
        # so unit tests without discord.py exercise the exact canonical schema.
        from uuid import uuid4

        if "avatar_inventory" not in profile:
            ids = list(legacy)
            equipped = profile.get("equipped_avatar")
            if equipped and equipped not in ids:
                ids.append(equipped)
            profile["avatar_inventory"] = list(dict.fromkeys(ids))
            copies = profile.setdefault("avatar_copies", {})
            for aid in ids:
                copies[aid] = max(_as_int(copies.get(aid)), ids.count(aid) - 1)
        profile.setdefault("avatar_copies", {})
        profile.setdefault("avatar_rewards", {})
        owned = profile["avatar_inventory"]
        if avatar_id in owned:
            copies = profile["avatar_copies"]
            copies[avatar_id] = _as_int(copies.get(avatar_id)) + 1
            return False
        owned.append(avatar_id)
        cards = profile.setdefault("avatar", {}).setdefault("cards", {})
        cards.pop(avatar_id, None)
        entry = cards.setdefault(avatar_id, {"level": 1, "xp": 0, "tier": 0})
        entry.update(stars=1, feeding=0, generation=uuid4().hex)
        return True

    AC.migrate(profile, legacy)
    return bool(AC.grant(profile, avatar_id))


def _owns_tala_item(profile: dict, item: dict[str, str]) -> bool:
    kind = item["kind"]
    iid = item["id"]
    if kind == "bey":
        inv = profile.get("inventory") or []
        return any(str(x).strip().lower() in (iid.lower(), item["name"].lower(), "wolborg") for x in inv)
    if kind == "avatar":
        canonical = {
            str(x).strip().lower()
            for x in (profile.get("avatar_inventory") or [])
            if x
        }
        legacy = {x.lower() for x in _legacy_avatar_ids(profile)}
        pending = _pending_avatar_reward_ids(profile)
        return iid.lower() in (canonical | legacy | pending)
    if kind == "profile_theme":
        from utils.profile_cosmetics import owned_themes
        return iid in owned_themes(profile)
    if kind == "info_theme":
        from utils.info_card_cosmetics import owned_info_themes
        return iid in owned_info_themes(profile)
    return False


def _grant_tala_item(profile: dict, item: dict[str, str]) -> tuple[bool, bool]:
    """Grant a Tala Set item. Returns (granted, queued_avatar)."""
    kind = item["kind"]
    iid = item["id"]
    if _owns_tala_item(profile, item):
        return False, False
    if kind == "bey":
        inv = profile.setdefault("inventory", [])
        inv.append(item["name"])
        if profile.get("active_beyblade") is None:
            profile["active_beyblade"] = item["name"]
        return True, False
    if kind == "avatar":
        # Grant directly into canonical avatar_inventory so the exclusive Tala Set
        # avatar is immediately owned and equippable in ;avatars / battle.
        _grant_canonical_avatar(profile, iid)
        return True, False
    if kind == "profile_theme":
        from utils.profile_cosmetics import grant_profile_theme
        return grant_profile_theme(profile, iid, equip=False), False
    if kind == "info_theme":
        from utils.info_card_cosmetics import grant_info_card_theme
        return grant_info_card_theme(profile, iid, equip=False), False
    return False, False


def _owns_winter_bey(profile: dict, bey: dict[str, str]) -> bool:
    inv = profile.get("inventory") or []
    return any(str(x).strip().lower() in (bey["id"].lower(), bey["name"].lower()) for x in inv)


def winter_box_rates_text(pity: int = 0) -> str:
    return (
        f"• **1%** — Tala Set Piece (Wolborg Bey / Wolborg Bit Beast / Tala Avatar / Winter Profile / Winter `;info`)\n"
        f"• **3%** — Winter Limited Bey (**Soar Phoenix** / **Beat Tyranno**)\n"
        f"• **10%** — Avatar Pack (Common/Rare) or Booster Pack\n"
        f"• **26%** — EXP Surge (15m–30m)\n"
        f"• **30%** — Snowflakes (35–90 ❄️)\n"
        f"• **30%** — Beycoins (2,000–6,000 🪙)\n"
        f"• **Pity:** Guaranteed **1 random unowned Tala Set piece** at **{WINTER_BOX_PITY_MAX}** opens "
        f"(currently **{pity}/{WINTER_BOX_PITY_MAX}**). Duplicates pay **+{WINTER_DUP_SNOWFLAKES} ❄️**."
    )


def open_presents(
    profile: dict,
    count: int = 1,
    *,
    rng: random.Random | None = None,
    now: float | None = None,
) -> dict:
    """Open 1–10 Winter Boxes with 100-open Tala Set pity guarantee."""
    r = rng or random
    n = _as_int(count)
    if n < 1 or n > 10:
        raise EventError("You can open between **1 and 10** Winter Boxes at a time.")

    ev = ensure_event_profile(profile, now)
    if ev["presents"] < n:
        raise EventError(
            f"You only have **{ev['presents']}** 🎁 Winter Box(es) (need **{n}**)."
        )

    ev["presents"] -= n

    total_coins = 0
    total_sf = 0
    total_surge_mins = 0
    avatar_packs: list[str] = []
    booster_packs = 0
    jackpots = 0
    tala_pulls: list[dict[str, str]] = []
    winter_bey_pulls: list[dict[str, str]] = []
    lines: list[str] = []

    for _ in range(n):
        ev["winter_box_pity"] = _as_int(ev.get("winter_box_pity")) + 1
        pity_hit = ev["winter_box_pity"] >= WINTER_BOX_PITY_MAX
        roll = r.random()

        if pity_hit or roll < 0.01:
            ev["winter_box_pity"] = 0
            unowned = [it for it in TALA_SET_ITEMS if not _owns_tala_item(profile, it)]
            if unowned:
                picked = r.choice(unowned)
                _grant_tala_item(profile, picked)
                tala_pulls.append(picked)
                tag = "🌟 **PITY GUARANTEE (100/100)!**" if pity_hit else "🌟 **TALA SET DROP!**"
                lines.append(f"{tag} {picked['emoji']} **{picked['name']}**")
            else:
                total_sf += WINTER_DUP_SNOWFLAKES
                lines.append(
                    f"🌟 **Tala Set Complete!** Duplicate converted to **+{WINTER_DUP_SNOWFLAKES} ❄️**"
                )
        elif roll < 0.04:
            picked_bey = r.choice(WINTER_LIMITED_BEYS)
            if _owns_winter_bey(profile, picked_bey):
                total_sf += WINTER_DUP_SNOWFLAKES
                lines.append(
                    f"{picked_bey['emoji']} **{picked_bey['name']}** (duplicate) → **+{WINTER_DUP_SNOWFLAKES} ❄️**"
                )
            else:
                profile.setdefault("inventory", []).append(picked_bey["name"])
                if profile.get("active_beyblade") is None:
                    profile["active_beyblade"] = picked_bey["name"]
                winter_bey_pulls.append(picked_bey)
                lines.append(f"{picked_bey['emoji']} **WINTER LIMITED!** **{picked_bey['name']}**")
        elif roll < 0.14:
            if r.random() < 0.5:
                tier = r.choice(("common", "rare"))
                avatar_packs.append(tier)
                lines.append(f"🖼️ **1× {tier.title()} Avatar Pack**")
            else:
                booster_packs += 1
                lines.append("📦 **1× Booster Pack**")
        elif roll < 0.40:
            mins = r.choice((15, 30))
            total_surge_mins += mins
            lines.append(f"⚡ **+{mins}m** EXP Surge")
        elif roll < 0.70:
            sf = r.randint(35, 90)
            total_sf += sf
            lines.append(f"❄️ **+{sf}** Snowflakes")
        else:
            c = r.randint(2_000, 6_000)
            total_coins += c
            lines.append(f"🪙 **+{c:,}** Beycoins")

    if total_coins:
        profile["coins"] = _as_int(profile.get("coins")) + total_coins
    if total_sf:
        grant_snowflakes(profile, total_sf, capped=False, now=now)
    if total_surge_mins:
        extend_xp_surge(profile, total_surge_mins, now=now)

    return {
        "opened": n,
        "coins": total_coins,
        "snowflakes": total_sf,
        "surge_minutes": total_surge_mins,
        "avatar_packs": avatar_packs,
        "booster_packs": booster_packs,
        "jackpots": jackpots,
        "tala_pulls": tala_pulls,
        "winter_bey_pulls": winter_bey_pulls,
        "pity": ev["winter_box_pity"],
        "pity_max": WINTER_BOX_PITY_MAX,
        "lines": lines,
        "remaining_presents": ev["presents"],
    }


def redeem_winter_coupon(
    profile: dict,
    *,
    rng: random.Random | None = None,
    now: float | None = None,
) -> dict:
    """Spend 1x Winter Coupon for 1 guaranteed unowned Winter item (or 1x Winter Box)."""
    r = rng or random
    ev = ensure_event_profile(profile, now)
    if ev["winter_coupons"] < WINTER_COUPON_ITEM_COST:
        raise EventError(
            f"You have **{ev['winter_coupons']}** 🎟️ Winter Coupon(s) (need **{WINTER_COUPON_ITEM_COST}**). "
            "Defeat **Tala (Wolborg)** to earn one!"
        )
    ev["winter_coupons"] -= WINTER_COUPON_ITEM_COST

    unowned_tala = [it for it in TALA_SET_ITEMS if not _owns_tala_item(profile, it)]
    if unowned_tala:
        picked = r.choice(unowned_tala)
        _grant_tala_item(profile, picked)
        return {
            "kind": "tala_set",
            "item": picked,
            "remaining_coupons": ev["winter_coupons"],
            "message": f"🎟️ Redeemed **1× Winter Coupon** → {picked['emoji']} **{picked['name']}**!",
        }

    unowned_beys = [b for b in WINTER_LIMITED_BEYS if not _owns_winter_bey(profile, b)]
    if unowned_beys:
        picked_bey = r.choice(unowned_beys)
        profile.setdefault("inventory", []).append(picked_bey["name"])
        if profile.get("active_beyblade") is None:
            profile["active_beyblade"] = picked_bey["name"]
        return {
            "kind": "winter_bey",
            "item": picked_bey,
            "remaining_coupons": ev["winter_coupons"],
            "message": f"🎟️ Redeemed **1× Winter Coupon** → {picked_bey['emoji']} **{picked_bey['name']}**!",
        }

    grant_presents(profile, 1, now=now)
    return {
        "kind": "winter_box",
        "item": {"id": "present", "name": "Winter Box", "emoji": "🎁"},
        "remaining_coupons": ev["winter_coupons"],
        "message": "🎟️ You own all Winter exclusives! Redeemed **1× Winter Coupon** → **1× Winter Box**!",
    }


def resolve_shop_key(raw: str) -> str | None:
    key = str(raw or "").strip().lower().replace(" ", "_").replace("-", "_")
    if key in SHOP_ITEMS:
        return key
    return SHOP_ALIASES.get(key)


def buy_shop_item(
    profile: dict,
    item_key: str,
    *,
    now: float | None = None,
    override: str | None = None,
) -> dict:
    """Validate and debit a Festive Event Shop purchase on `profile`."""
    if not is_shop_open(now, override=override):
        raise EventError("The Winter Stadium Shop is currently closed.")

    key = resolve_shop_key(item_key)
    if not key:
        valid = ", ".join(f"`{k}`" for k in SHOP_ITEMS)
        raise EventError(f"Unknown shop item `{item_key}`. Valid items: {valid}")

    item = SHOP_ITEMS[key]
    ev = ensure_event_profile(profile, now)

    if item["kind"] == "profile_theme":
        from utils.profile_cosmetics import owned_themes, grant_profile_theme
        if item["value"] in owned_themes(profile):
            raise EventError(f"You already own **{item['name']}**!")
    elif item["kind"] == "info_theme":
        from utils.info_card_cosmetics import owned_info_themes, grant_info_card_theme
        if item["value"] in owned_info_themes(profile):
            raise EventError(f"You already own **{item['name']}**!")

    daily_limit = item.get("daily_limit")
    counts = ev["shop_daily"]["counts"]
    bought_today = _as_int(counts.get(key))
    if daily_limit is not None and bought_today >= int(daily_limit):
        raise EventError(
            f"Daily limit reached for **{item['name']}** ({daily_limit}/day). Resets at **00:00 IST**."
        )

    cost = int(item["cost"])
    if ev["snowflakes"] < cost:
        raise EventError(
            f"**{item['name']}** costs ❄️ **{cost:,}** — you have **{ev['snowflakes']:,}** "
            f"(need **{cost - ev['snowflakes']:,}** more)."
        )

    ev["snowflakes"] -= cost
    counts[key] = bought_today + 1

    kind = item["kind"]
    val = item["value"]
    if kind == "profile_theme":
        from utils.profile_cosmetics import grant_profile_theme
        grant_profile_theme(profile, val, equip=True)
    elif kind == "info_theme":
        from utils.info_card_cosmetics import grant_info_card_theme
        grant_info_card_theme(profile, val, equip=True)
    elif kind == "present":
        grant_presents(profile, int(val), now=now)
    elif kind == "surge_minutes":
        extend_xp_surge(profile, int(val), now=now)
    elif kind == "coins":
        profile["coins"] = _as_int(profile.get("coins")) + int(val)
    # booster_pack and avatar_pack are resolved by the caller using the bot's real pack rollers

    return {
        "key": key,
        "item": item,
        "spent": cost,
        "remaining_snowflakes": ev["snowflakes"],
    }


def validate_gift(
    sender_profile: dict,
    sender_id: int,
    recipient_id: int,
    kind: str,
    amount: int,
    *,
    sender_created_at_ts: float | None = None,
    now: float | None = None,
    override: str | None = None,
) -> tuple[str, int]:
    """Validate Secret Santa gifting rules and return normalized (kind, amount)."""
    if not is_earning_open(now, override=override):
        raise EventError(f"Secret Santa gifting is only open during **{EVENT_WINDOW_LABEL}**.")
    if int(sender_id) == int(recipient_id):
        raise EventError("You can't send a Secret Santa gift to yourself! 🎅")

    t = now_ts(now)
    if sender_created_at_ts is not None and (t - float(sender_created_at_ts)) < GIFT_MIN_ACCOUNT_AGE_S:
        raise EventError("Your Discord account must be at least **24 hours old** to send gifts.")

    ev = ensure_event_profile(sender_profile, now)
    if ev["gifts_sent_count"] >= GIFT_DAILY_LIMIT:
        raise EventError(f"You've already sent **{GIFT_DAILY_LIMIT}/{GIFT_DAILY_LIMIT}** gifts today! Resets at **00:00 IST**.")

    norm = str(kind or "").strip().lower()
    if norm in ("present", "presents", "box", "giftbox", "gift"):
        norm = "present"
        cap = GIFT_MAX_PRESENTS_PER_GIFT
    elif norm in ("snowflakes", "snowflake", "sf", "flake", "flakes"):
        norm = "snowflakes"
        cap = GIFT_MAX_SNOWFLAKES_PER_GIFT
    else:
        raise EventError("Gift type must be `present` or `snowflakes`.")

    amt = _as_int(amount)
    if amt < 1 or amt > cap:
        raise EventError(f"You can gift between **1 and {cap}** {norm} at a time.")

    if norm == "present" and ev["presents"] < amt:
        raise EventError(f"You only have **{ev['presents']}** 🎁 Mystery Present Box(es).")
    if norm == "snowflakes" and ev["snowflakes"] < amt:
        raise EventError(f"You only have **{ev['snowflakes']:,}** ❄️ Snowflakes.")

    return norm, amt


# ── Frost Dragoon Holiday Raid Boss Helpers ───────────────────────────────────

def prune_active_players(guild_state: dict, now: float | None = None, window_s: float = 24 * 3600) -> int:
    t = now_ts(now)
    ap = guild_state.setdefault("active_players", {})
    stale = [uid for uid, ts in ap.items() if (t - float(ts or 0)) > window_s]
    for uid in stale:
        ap.pop(uid, None)
    return len(ap)


def compute_boss_max_hp(active_player_count: int) -> int:
    n = max(1, _as_int(active_player_count, 1))
    hp = BOSS_BASE_HP + (n - 1) * BOSS_HP_PER_PLAYER
    return max(BOSS_MIN_HP, min(BOSS_MAX_HP, hp))


def create_boss_doc(
    channel_id: int,
    active_player_count: int,
    *,
    hp_override: int | None = None,
    name: str = BOSS_NAME,
    now: float | None = None,
) -> dict:
    t = now_ts(now)
    max_hp = (
        max(1_000, min(500_000, int(hp_override)))
        if hp_override is not None
        else compute_boss_max_hp(active_player_count)
    )
    return {
        "name": name,
        "channel_id": int(channel_id),
        "max_hp": max_hp,
        "hp": max_hp,
        "spawned_at": t,
        "expires_at": t + BOSS_WINDOW_S,
        "active_scale_players": max(1, _as_int(active_player_count, 1)),
        "damage": {},      # {uid_str: total_damage}
        "cooldowns": {},   # {uid_str: last_hit_ts}
        "last_hitter": None,
    }


def is_boss_live(boss: dict | None, now: float | None = None) -> bool:
    if not isinstance(boss, dict):
        return False
    if _as_int(boss.get("hp")) <= 0:
        return False
    return now_ts(now) < float(boss.get("expires_at") or 0)


def roll_boss_damage(atk_stat: int, *, rng: random.Random | None = None) -> tuple[int, bool]:
    r = rng or random
    base = max(40, int(atk_stat))
    dmg = int(round(base * r.uniform(4.2, 6.0)))
    is_crit = r.random() < BOSS_CRIT_CHANCE
    if is_crit:
        dmg = int(round(dmg * BOSS_CRIT_MULT))
    return max(50, dmg), is_crit


def apply_boss_hit(
    boss: dict,
    user_id: int,
    atk_stat: int,
    *,
    now: float | None = None,
    rng: random.Random | None = None,
) -> dict:
    """Apply a hit to Frost Dragoon with 30s per-player cooldown and HP clamping."""
    if not is_boss_live(boss, now):
        raise EventError("There is no active **Frost Dragoon** raid right now.")
    t = now_ts(now)
    uid = str(int(user_id))
    cooldowns = boss.setdefault("cooldowns", {})
    last_hit = float(cooldowns.get(uid) or 0)
    wait = BOSS_COOLDOWN_S - (t - last_hit)
    if wait > 0:
        raise EventError(f"Cooldown active! Attack again in **{math.ceil(wait)}s**.")

    raw_dmg, is_crit = roll_boss_damage(atk_stat, rng=rng)
    cur_hp = max(0, _as_int(boss.get("hp")))
    dealt = min(raw_dmg, cur_hp)
    boss["hp"] = cur_hp - dealt
    cooldowns[uid] = t
    dmg_map = boss.setdefault("damage", {})
    dmg_map[uid] = _as_int(dmg_map.get(uid)) + dealt
    boss["last_hitter"] = uid

    return {
        "dealt": dealt,
        "raw_damage": raw_dmg,
        "crit": is_crit,
        "hp": boss["hp"],
        "max_hp": _as_int(boss.get("max_hp"), 1),
        "killed": boss["hp"] <= 0,
        "total_damage": dmg_map[uid],
    }


def compute_boss_payouts(boss: dict) -> list[dict]:
    """Compute proportional Snowflakes, Coins, and Top-3 Present Boxes on kill."""
    dmg_map: dict[str, int] = {
        str(k): _as_int(v) for k, v in (boss.get("damage") or {}).items() if _as_int(v) > 0
    }
    if not dmg_map:
        return []
    total_dmg = sum(dmg_map.values())
    participants = len(dmg_map)
    sf_pool = BOSS_SF_POOL_BASE + participants * BOSS_SF_POOL_PER_PLAYER
    coin_pool = BOSS_COIN_POOL_BASE + participants * BOSS_COIN_POOL_PER_PLAYER
    killer_id = str(boss.get("last_hitter") or "")

    ranked = sorted(dmg_map.items(), key=lambda kv: kv[1], reverse=True)
    payouts: list[dict] = []
    for rank_idx, (uid, dmg) in enumerate(ranked):
        share = dmg / total_dmg if total_dmg else 0.0
        sf = BOSS_SF_MIN_PARTICIPATION + int(round(sf_pool * share))
        coins = BOSS_COIN_MIN_PARTICIPATION + int(round(coin_pool * share))
        presents = BOSS_TOP3_PRESENTS[rank_idx] if rank_idx < len(BOSS_TOP3_PRESENTS) else 0
        is_killer = uid == killer_id
        if is_killer:
            sf += BOSS_KILLER_BONUS_SF
        payouts.append({
            "user_id": int(uid),
            "rank": rank_idx + 1,
            "damage": dmg,
            "share": share,
            "snowflakes": sf,
            "coins": coins,
            "presents": presents,
            "killer": is_killer,
        })
    return payouts


def hp_bar(cur: int, mx: int, length: int = 12) -> str:
    pct = max(0.0, min(1.0, cur / max(1, mx)))
    filled = round(pct * length)
    return "🟦" * filled + "⬛" * (length - filled)


def progress_bar(cur: int, target: int, length: int = 10) -> str:
    pct = max(0.0, min(1.0, cur / max(1, target)))
    filled = round(pct * length)
    return "❄️" * filled + "▫️" * (length - filled)
